"""Main orchestration engine for sim_poly_bonds (Prefilter -> Vertex Grounding -> RECHECK_3S -> Paper Exec)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .bond_verifier import BondVerificationResult, VertexBondError, VertexBondVerifier
from .config import BondsConfig
from .db import BondsDB
from .orderbook import (
    BondSellQuote,
    compute_taker_fee_usd,
    extract_best_bid_ask,
    simulate_buy_bond,
    simulate_sell_shares,
)
from .polymarket_api import PolymarketAPIError, PolymarketBondsClient, resolve_position_from_sources
from .prefilter import (
    DeadlineReject,
    SportsUnproposedReject,
    check_book_dispute_signals,
    check_sports_proposed_guard,
    extract_bond_candidates,
    is_deadline_reached_or_proposed,
    is_uma_disputed,
)

logger = logging.getLogger("poly_bonds.engine")


def compute_position_budget_cap(
    *,
    cash_usd: float,
    total_open_cost_usd: float,
    event_open_cost_usd: float,
    cfg: BondsConfig,
) -> float:
    """Compute max allowed USD allocation for one bond position under strict asymmetric-risk caps.

    Caps:
    - Single position cap: `4%` equity (`$80` at `$2,000`)
    - Single event cap: `4%` equity (`$80` at `$2,000`)
    - Total portfolio exposure cap: `75%` equity (`$1,500`)
    - Minimum cash reserve: `25%` equity (`$500`)
    """
    equity = max(0.0, cash_usd + total_open_cost_usd)
    if equity <= 0.0:
        return 0.0
    max_single = equity * cfg.max_position_equity_pct
    max_event = max(0.0, equity * cfg.max_event_exposure_pct - event_open_cost_usd)
    max_total = max(0.0, equity * cfg.max_total_exposure_pct - total_open_cost_usd)
    max_cash = max(0.0, cash_usd - equity * cfg.min_cash_reserve_pct)
    return round(max(0.0, min(max_single, max_event, max_total, max_cash)), 2)


class BondsEngine:
    """Isolated Paper-Mode Settlement Bonds engine with anti-dispute stop and RECHECK_3S."""

    def __init__(
        self,
        *,
        cfg: BondsConfig,
        db: BondsDB,
        api: PolymarketBondsClient,
        verifier: VertexBondVerifier,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.api = api
        self.verifier = verifier
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._consecutive_api_errors: int = 0
        self._skip_last_logged: dict[tuple[str, str], float] = {}

    async def _log_skip_throttled(
        self,
        *,
        reason: str,
        condition_id: str,
        event_slug: str = "",
        question: str = "",
        outcome: str = "",
        price: float | None = None,
        net_roi: float | None = None,
        volume_usd: float | None = None,
        details: str = "",
        force: bool = False,
    ) -> None:
        now_m = time.monotonic()
        key = (condition_id.lower(), reason)
        if not force:
            prev = self._skip_last_logged.get(key, 0.0)
            if prev > 0.0 and (now_m - prev) < float(self.cfg.skip_throttle_seconds):
                return
        self._skip_last_logged[key] = now_m
        await self.db.log_skip(
            reason=reason,
            condition_id=condition_id,
            event_slug=event_slug,
            question=question,
            outcome=outcome,
            price=price,
            net_roi=net_roi,
            volume_usd=volume_usd,
            details=details,
        )

    # ------------------------------------------------------------------
    # Vertex AI Daily Budget Tracking
    # ------------------------------------------------------------------

    async def _get_vertex_daily_verifications(self, day_key: str) -> int:
        saved_day = await self.db.get_meta("vertex_day_key", "")
        if saved_day != day_key:
            await self.db.set_meta("vertex_day_key", day_key)
            await self.db.set_meta("vertex_verifications_today", "0")
            await self.db.set_meta("vertex_tokens_in_today", "0")
            await self.db.set_meta("vertex_tokens_out_today", "0")
            return 0
        try:
            return int(await self.db.get_meta("vertex_verifications_today", "0"))
        except ValueError:
            return 0

    async def _increment_vertex_usage(self, day_key: str, tokens_in: int, tokens_out: int) -> int:
        cur = await self._get_vertex_daily_verifications(day_key)
        new_count = cur + 1
        t_in = int(await self.db.get_meta("vertex_tokens_in_today", "0") or 0) + max(0, int(tokens_in))
        t_out = int(await self.db.get_meta("vertex_tokens_out_today", "0") or 0) + max(0, int(tokens_out))
        await self.db.set_meta("vertex_verifications_today", str(new_count))
        await self.db.set_meta("vertex_tokens_in_today", str(t_in))
        await self.db.set_meta("vertex_tokens_out_today", str(t_out))
        return new_count

    # ------------------------------------------------------------------
    # Kill-Switch & Watermarks (-8% daily, -12% peak, 10 API errors)
    # ------------------------------------------------------------------

    async def check_kill_switch_and_watermarks(self, now_utc: datetime) -> tuple[bool, str | None]:
        state = await self.db.get_bot_state()
        if not state:
            return False, "missing_bot_state"
        if not bool(state.get("is_active", 0)):
            return False, str(state.get("pause_reason") or "paused")

        open_cost, _ = await self.db.get_open_exposure_totals()
        equity = round(float(state["cash_usd"]) + open_cost, 4)

        today = now_utc.strftime("%Y-%m-%d")
        reset_date = str(state.get("daily_reset_date") or "")
        peak = max(float(state.get("peak_equity_usd") or equity), equity)
        daily_start = float(state.get("daily_start_equity_usd") or equity)
        if reset_date != today:
            daily_start = equity
            reset_date = today

        if (
            abs(peak - float(state.get("peak_equity_usd") or 0.0)) > 1e-4
            or reset_date != str(state.get("daily_reset_date") or "")
        ):
            await self.db.update_watermarks(
                peak_equity_usd=peak,
                daily_start_equity_usd=daily_start,
                daily_reset_date=reset_date,
            )

        if daily_start > 0.0:
            daily_dd = (daily_start - equity) / daily_start
            if daily_dd >= self.cfg.kill_switch.max_daily_loss_pct:
                reason = f"kill_switch_daily_loss ({daily_dd * 100:.1f}% >= {self.cfg.kill_switch.max_daily_loss_pct * 100:.0f}%)"
                await self.db.set_bot_active(False, reason)
                logger.error("KILL SWITCH TRIGGERED: %s", reason)
                return False, reason

        if peak > 0.0:
            total_dd = (peak - equity) / peak
            if total_dd >= self.cfg.kill_switch.max_drawdown_pct:
                reason = f"kill_switch_max_drawdown ({total_dd * 100:.1f}% >= {self.cfg.kill_switch.max_drawdown_pct * 100:.0f}%)"
                await self.db.set_bot_active(False, reason)
                logger.error("KILL SWITCH TRIGGERED: %s", reason)
                return False, reason

        if self._consecutive_api_errors >= self.cfg.kill_switch.max_consecutive_api_errors:
            reason = f"kill_switch_api_errors ({self._consecutive_api_errors})"
            await self.db.set_bot_active(False, reason)
            logger.error("KILL SWITCH TRIGGERED: %s", reason)
            return False, reason

        return True, None

    # ------------------------------------------------------------------
    # Resolution & Active Position Protection (BOND_DISPUTE_STOP / BOND_EARLY_EXIT)
    # ------------------------------------------------------------------

    async def process_resolutions(self) -> int:
        open_positions = await self.db.get_open_positions()
        if not open_positions:
            return 0

        resolved = 0
        for pos in open_positions:
            cid = str(pos["condition_id"])
            try:
                clob_m = await self.api.get_clob_market(cid)
            except PolymarketAPIError:
                clob_m = None

            ok, px, note = resolve_position_from_sources(clob_m, None, str(pos["token_id"]), str(pos["side"]))
            if not ok:
                try:
                    gamma_m = await self.api.get_gamma_market_by_condition(cid)
                except PolymarketAPIError:
                    gamma_m = None
                ok, px, note = resolve_position_from_sources(clob_m, gamma_m, str(pos["token_id"]), str(pos["side"]))

            if ok and px is not None:
                payout, pnl, cash_after = await self.db.resolve_position(
                    position=pos,
                    settlement_price=px,
                    note=f"BOND_RESOLVE;{note}",
                )
                resolved += 1
                logger.info(
                    "RESOLVE pos#%s side=%s px=%.2f payout=$%.2f pnl=%+.2f cash=$%.2f",
                    pos["id"],
                    pos["side"],
                    px,
                    payout,
                    pnl,
                    cash_after,
                )
        return resolved

    async def process_active_position_exits(self) -> tuple[int, int]:
        """Monitor OPEN positions every cycle:
        1. `BOND_DISPUTE_STOP`: if `best_bid < $0.85` OR Gamma `umaResolutionStatus` becomes `disputed` -> immediate exit!
        2. `BOND_EARLY_EXIT`: if net exit bid >= `$0.997` after fee -> lock profit early and recycle cash!
        """
        open_positions = await self.db.get_open_positions()
        if not open_positions:
            return 0, 0

        token_ids = [str(p["token_id"]) for p in open_positions]
        books = await self.api.get_orderbooks_batch(token_ids)

        dispute_stops = 0
        early_exits = 0

        for pos in open_positions:
            cid = str(pos["condition_id"])
            tid = str(pos["token_id"])
            shares = float(pos["shares"])
            fee_rate = float(pos.get("fee_rate", self.cfg.default_fee_rate))
            fee_exp = float(pos.get("fee_exponent", self.cfg.default_fee_exponent))
            book = books.get(tid)

            best_bid, _ = extract_best_bid_ask(book)
            try:
                gamma_m = await self.api.get_gamma_market_by_condition(cid)
            except PolymarketAPIError:
                gamma_m = None
            uma_status = str((gamma_m or {}).get("umaResolutionStatus") or "").strip().lower()

            disputed = is_uma_disputed(uma_status)
            bid_crashed = best_bid > 0.0 and best_bid < self.cfg.dispute_stop_bid_threshold

            sell_q = simulate_sell_shares(book, shares, fee_rate=fee_rate, fee_exponent=fee_exp)

            if disputed or bid_crashed:
                # Emergency exit at CLOB bids (fallback to best_bid if book is thinner than shares)
                if not sell_q.ok:
                    exec_px = best_bid if best_bid > 0.0 else 0.01
                    gross = round(shares * exec_px, 4)
                    fee = round(compute_taker_fee_usd(shares, exec_px, fee_rate=fee_rate, fee_exponent=fee_exp), 4)
                    net = round(max(0.0, gross - fee), 4)
                    sell_q = BondSellQuote(
                        ok=True,
                        shares=shares,
                        gross_usd=gross,
                        fee_usd=fee,
                        net_payout_usd=net,
                        exit_vwap=exec_px,
                        net_bid_per_share=round(net / shares, 6) if shares > 0 else 0.0,
                        best_bid=best_bid,
                        levels_consumed=1,
                    )
                trigger = f"uma={uma_status}" if disputed else f"best_bid={best_bid:.4f}<{self.cfg.dispute_stop_bid_threshold:.2f}"
                payout, pnl, cash_after = await self.db.close_position_market_exit(
                    position=pos,
                    sell_quote=sell_q,
                    action="BOND_DISPUTE_STOP",
                    note=f"BOND_DISPUTE_STOP;{trigger};exit_vwap={sell_q.exit_vwap:.4f}",
                )
                dispute_stops += 1
                logger.warning(
                    "BOND_DISPUTE_STOP pos#%s (%s) exit_vwap=%.4f payout=$%.2f pnl=%+.2f cash=$%.2f",
                    pos["id"],
                    trigger,
                    sell_q.exit_vwap,
                    payout,
                    pnl,
                    cash_after,
                )
                continue

            if (
                self.cfg.early_exit_enabled
                and sell_q.ok
                and sell_q.net_bid_per_share >= self.cfg.early_exit_net_bid_threshold - 1e-9
                and sell_q.net_payout_usd > float(pos["cost_usd"])
            ):
                payout, pnl, cash_after = await self.db.close_position_market_exit(
                    position=pos,
                    sell_quote=sell_q,
                    action="BOND_EARLY_EXIT",
                    note=f"BOND_EARLY_EXIT;net_bid={sell_q.net_bid_per_share:.4f}>={self.cfg.early_exit_net_bid_threshold:.3f}",
                )
                early_exits += 1
                logger.info(
                    "BOND_EARLY_EXIT pos#%s net_bid=%.4f payout=$%.2f pnl=%+.2f cash=$%.2f",
                    pos["id"],
                    sell_q.net_bid_per_share,
                    payout,
                    pnl,
                    cash_after,
                )

        return dispute_stops, early_exits

    # ------------------------------------------------------------------
    # Full 60s Scan Cycle
    # ------------------------------------------------------------------

    async def run_cycle(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        now_utc = self._now_fn()
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        day_key = now_utc.strftime("%Y-%m-%d")

        resolved_count = 0
        dispute_stops = 0
        early_exits = 0
        opened_count = 0
        window_closed_count = 0
        verified_live = 0
        cache_hits = 0
        approved_count = 0
        vertex_errors = 0

        try:
            # 1. Settle resolved markets and protect open positions FIRST (even if paused)
            resolved_count = await self.process_resolutions()
            dispute_stops, early_exits = await self.process_active_position_exits()

            # 2. Check kill-switch / pause status
            active_ok, pause_reason = await self.check_kill_switch_and_watermarks(now_utc)
            if not active_ok:
                acct = await self.db.check_accounting()
                summary = {
                    "scanned_at": now_iso,
                    "status": "paused",
                    "pause_reason": pause_reason,
                    "resolved": resolved_count,
                    "dispute_stops": dispute_stops,
                    "early_exits": early_exits,
                    "accounting_ok": acct["accounting_ok"],
                    "http_429_count": self.api.http_429_count,
                }
                await self.db.set_meta("last_scan_at", now_iso)
                await self.db.set_meta("last_scan_summary_json", json.dumps(summary))
                await self.db.set_meta("accounting_ok", "1" if acct["accounting_ok"] else "0")
                return summary

            # 3. Step 1 Python Prefilter over Gamma markets
            raw_markets = await self.api.fetch_candidate_markets(
                max_hours_to_end=self.cfg.max_hours_to_end,
                max_pages_soon=self.cfg.max_markets_pages_soon,
                max_pages_top=self.cfg.max_markets_pages_top,
                per_page=self.cfg.markets_per_page,
            )
            before_deadline_rejects: list[DeadlineReject] = []
            sports_unproposed_rejects: list[SportsUnproposedReject] = []
            candidates, gamma_disputes = extract_bond_candidates(
                raw_markets,
                now_utc=now_utc,
                min_price=self.cfg.min_price,
                max_price=self.cfg.max_price,
                min_volume_usd=self.cfg.min_market_volume_usd,
                max_hours_to_end=self.cfg.max_hours_to_end,
                default_fee_rate=self.cfg.default_fee_rate,
                default_fee_exponent=self.cfg.default_fee_exponent,
                deadline_rejects_out=before_deadline_rejects,
                sports_rejects_out=sports_unproposed_rejects,
            )

            for dr in gamma_disputes:
                await self._log_skip_throttled(
                    reason="SKIP_DISPUTE_RISK",
                    condition_id=dr.condition_id,
                    event_slug=dr.event_slug,
                    question=dr.question,
                    outcome=dr.outcome,
                    price=dr.price,
                    volume_usd=dr.volume_usd,
                    details=dr.details,
                )

            for sr in sports_unproposed_rejects:
                await self._log_skip_throttled(
                    reason="SKIP_SPORTS_UNPROPOSED",
                    condition_id=sr.condition_id,
                    event_slug=sr.event_slug,
                    question=sr.question,
                    outcome=sr.outcome,
                    price=sr.price,
                    volume_usd=sr.volume_usd,
                    details=sr.details,
                )
            if sports_unproposed_rejects:
                sample_sp = sports_unproposed_rejects[0]
                logger.info(
                    "SKIP_SPORTS_UNPROPOSED blocked %d unproposed sports market(s) before Vertex AI (e.g. '%s' %s)",
                    len(sports_unproposed_rejects),
                    sample_sp.question[:58],
                    sample_sp.details,
                )

            for bdr in before_deadline_rejects:
                await self._log_skip_throttled(
                    reason="SKIP_BEFORE_DEADLINE",
                    condition_id=bdr.condition_id,
                    event_slug=bdr.event_slug,
                    question=bdr.question,
                    outcome=bdr.outcome,
                    price=bdr.price,
                    volume_usd=bdr.volume_usd,
                    details=bdr.details,
                )
            if before_deadline_rejects:
                sample = before_deadline_rejects[0]
                logger.info(
                    "SKIP_BEFORE_DEADLINE blocked %d pre-deadline market(s) before Vertex AI (e.g. '%s' %s)",
                    len(before_deadline_rejects),
                    sample.question[:58],
                    sample.details,
                )

            # 4. Batch fetch CLOB books for candidate target + opposite tokens
            state = await self.db.get_bot_state()
            total_open_cost, by_event = await self.db.get_open_exposure_totals()
            base_budget_cap = compute_position_budget_cap(
                cash_usd=float(state["cash_usd"]),
                total_open_cost_usd=total_open_cost,
                event_open_cost_usd=0.0,
                cfg=self.cfg,
            )

            passed_book_stage: list[tuple[Any, Any]] = []
            if candidates:
                tok_ids: list[str] = []
                for c in candidates:
                    tok_ids.append(c.target_token_id)
                    tok_ids.append(c.opposite_token_id)
                books = await self.api.get_orderbooks_batch(tok_ids)

                for c in candidates:
                    if await self.db.has_open_or_recent_market(c.condition_id):
                        continue
                    t_book = books.get(c.target_token_id)
                    o_book = books.get(c.opposite_token_id)

                    safe_book, dispute_detail = check_book_dispute_signals(
                        t_book,
                        o_book,
                        uma_status=c.uma_status,
                        max_spread=self.cfg.max_spread,
                        max_opposite_best_bid=self.cfg.max_opposite_best_bid,
                    )
                    if not safe_book:
                        await self._log_skip_throttled(
                            reason="SKIP_DISPUTE_RISK",
                            condition_id=c.condition_id,
                            event_slug=c.event_slug,
                            question=c.question,
                            outcome=c.target_outcome,
                            price=c.gamma_target_price,
                            volume_usd=c.volume_usd,
                            details=str(dispute_detail or "book_dispute_guard"),
                        )
                        continue

                    probe_budget = max(self.cfg.min_position_usd, base_budget_cap or self.cfg.min_position_usd)
                    quote = simulate_buy_bond(
                        t_book,
                        target_budget_usd=probe_budget,
                        min_position_usd=self.cfg.min_position_usd,
                        min_price=self.cfg.min_price,
                        max_price=self.cfg.max_price,
                        min_net_roi=self.cfg.min_net_roi,
                        max_spread=self.cfg.max_spread,
                        depth_buffer_multiplier=self.cfg.depth_buffer_multiplier,
                        fee_rate=c.fee_rate,
                        fee_exponent=c.fee_exponent,
                    )
                    if not quote.ok:
                        reason = quote.reject_reason or "SKIP_NET_ROI"
                        if reason in ("SKIP_EMPTY_BOOK", "SKIP_PRICE_WINDOW"):
                            # Keep funnel focused on actionable skips; log net_roi / liquidity / dispute
                            if reason == "SKIP_PRICE_WINDOW":
                                continue
                            reason = "SKIP_LIQUIDITY"
                        await self._log_skip_throttled(
                            reason=reason,
                            condition_id=c.condition_id,
                            event_slug=c.event_slug,
                            question=c.question,
                            outcome=c.target_outcome,
                            price=quote.entry_vwap or quote.best_ask or c.gamma_target_price,
                            net_roi=quote.net_roi,
                            volume_usd=c.volume_usd,
                            details=f"best_ask={quote.best_ask:.4f};spread={quote.spread:.4f};depth=${quote.depth_usd_within_cap:.0f}",
                        )
                        continue

                    passed_book_stage.append((c, quote))

            # 5. Step 2 Two-Stage Vertex AI + Google Search Grounding verification + Step 3 RECHECK_3S
            for cand, initial_quote in passed_book_stage:
                # Defense-in-depth hard locks BEFORE cache lookup / Vertex AI call
                sp_ok, sp_detail = check_sports_proposed_guard(
                    is_sports=cand.is_sports,
                    uma_status=cand.uma_status,
                    sports_signal=cand.sports_signal,
                )
                if not sp_ok:
                    await self._log_skip_throttled(
                        reason="SKIP_SPORTS_UNPROPOSED",
                        condition_id=cand.condition_id,
                        event_slug=cand.event_slug,
                        question=cand.question,
                        outcome=cand.target_outcome,
                        price=initial_quote.entry_vwap,
                        net_roi=initial_quote.net_roi,
                        volume_usd=cand.volume_usd,
                        details=f"PRE_VERTEX:{sp_detail}",
                    )
                    continue

                dl_ok, dl_detail = is_deadline_reached_or_proposed(
                    end_date=cand.end_date,
                    uma_status=cand.uma_status,
                    now_utc=now_utc,
                )
                if not dl_ok:
                    await self._log_skip_throttled(
                        reason="SKIP_BEFORE_DEADLINE",
                        condition_id=cand.condition_id,
                        event_slug=cand.event_slug,
                        question=cand.question,
                        outcome=cand.target_outcome,
                        price=initial_quote.entry_vwap,
                        net_roi=initial_quote.net_roi,
                        volume_usd=cand.volume_usd,
                        details=f"PRE_VERTEX:{dl_detail}",
                    )
                    continue

                # Re-check capital & exposure caps before spending Vertex credits / entering
                state = await self.db.get_bot_state()
                total_open_cost, by_event = await self.db.get_open_exposure_totals()
                budget_cap = compute_position_budget_cap(
                    cash_usd=float(state["cash_usd"]),
                    total_open_cost_usd=total_open_cost,
                    event_open_cost_usd=by_event.get(cand.event_slug, 0.0),
                    cfg=self.cfg,
                )
                if budget_cap < self.cfg.min_position_usd:
                    continue

                # Check fresh cache first (`bond_verifications`)
                cached = await self.db.get_cached_verification(
                    cand.condition_id, cand.target_outcome, now_iso=now_iso
                )
                verdict: BondVerificationResult | None = None
                if cached is not None:
                    cache_hits += 1
                    verdict = BondVerificationResult(
                        fact_confirmed=bool(cached["fact_confirmed"]),
                        confirmed_outcome=str(cached["confirmed_outcome"]),
                        dispute_risk=str(cached["dispute_risk"]),
                        confidence=float(cached["confidence"]),
                        source_url=str(cached["source_url"] or ""),
                        expected_settlement_hours=cached.get("expected_settlement_hours"),
                        reason=str(cached["reason"] or ""),
                        model_name=str(cached["model_name"] or ""),
                        used_grounding=bool(cached.get("used_grounding")),
                    )
                else:
                    if not self.verifier.is_configured:
                        continue
                    if verified_live >= self.cfg.vertex.max_verifications_per_cycle:
                        continue
                    used_today = await self._get_vertex_daily_verifications(day_key)
                    if used_today >= self.cfg.vertex.max_verifications_per_day:
                        continue

                    try:
                        verdict = await self.verifier.verify_candidate(cand, now_utc=now_utc)
                    except VertexBondError as exc:
                        vertex_errors += 1
                        logger.warning("Vertex verify_candidate error for %s: %s", cand.condition_id[:16], exc)
                        continue

                    verified_live += 1
                    await self._increment_vertex_usage(day_key, verdict.tokens_in, verdict.tokens_out)

                    # Cache policy:
                    # - dispute_risk == 'HIGH' -> permanent cache (ttl_until = None)
                    # - fact_confirmed == False -> cache for 4 hours (not_confirmed_cache_hours)
                    # - confirmed & LOW/MEDIUM -> cache for 24 hours (confirmed_cache_hours)
                    if verdict.dispute_risk.upper() == "HIGH":
                        ttl_until: str | None = None
                    elif not verdict.fact_confirmed:
                        ttl_until = (now_utc + timedelta(hours=self.cfg.not_confirmed_cache_hours)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )
                    else:
                        ttl_until = (now_utc + timedelta(hours=self.cfg.confirmed_cache_hours)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )

                    await self.db.upsert_verification(
                        condition_id=cand.condition_id,
                        outcome=cand.target_outcome,
                        question=cand.question,
                        event_slug=cand.event_slug,
                        end_date=cand.end_date,
                        uma_status=cand.uma_status,
                        target_price=initial_quote.entry_vwap,
                        fact_confirmed=verdict.fact_confirmed,
                        confirmed_outcome=verdict.confirmed_outcome,
                        dispute_risk=verdict.dispute_risk,
                        confidence=verdict.confidence,
                        source_url=verdict.source_url,
                        expected_settlement_hours=verdict.expected_settlement_hours,
                        reason=verdict.reason,
                        model_name=verdict.model_name,
                        tokens_in=verdict.tokens_in,
                        tokens_out=verdict.tokens_out,
                        used_grounding=verdict.used_grounding,
                        checked_at=now_iso,
                        ttl_until=ttl_until,
                    )
                    logger.info(
                        "VERTEX_BOND_CHECK %s | out=%s confirmed=%s risk=%s conf=%.2f | q='%s' | url=%s",
                        "APPROVED" if verdict.is_approved(cand.target_outcome, min_confidence=self.cfg.vertex.min_confidence) else "REJECTED",
                        verdict.confirmed_outcome,
                        verdict.fact_confirmed,
                        verdict.dispute_risk,
                        verdict.confidence,
                        cand.question[:58],
                        verdict.source_url[:60] if verdict.source_url else "-",
                    )

                if verdict is None:
                    continue

                if not verdict.is_approved(cand.target_outcome, min_confidence=self.cfg.vertex.min_confidence):
                    skip_code = (
                        "SKIP_DISPUTE_RISK"
                        if verdict.dispute_risk.upper() in ("HIGH", "MEDIUM") and verdict.fact_confirmed
                        else ("SKIP_DISPUTE_RISK" if verdict.dispute_risk.upper() == "HIGH" else "SKIP_NOT_CONFIRMED")
                    )
                    await self._log_skip_throttled(
                        reason=skip_code,
                        condition_id=cand.condition_id,
                        event_slug=cand.event_slug,
                        question=cand.question,
                        outcome=cand.target_outcome,
                        price=initial_quote.entry_vwap,
                        net_roi=initial_quote.net_roi,
                        volume_usd=cand.volume_usd,
                        details=f"risk={verdict.dispute_risk};conf={verdict.confidence:.2f};{verdict.reason[:180]}",
                    )
                    continue

                approved_count += 1
                if opened_count >= self.cfg.max_new_entries_per_cycle:
                    continue

                # Step 3: Mandatory anti-HFT RECHECK_3S
                if self.cfg.recheck_delay_seconds > 0.0:
                    await self._sleep_fn(self.cfg.recheck_delay_seconds)

                live_books = await self.api.get_orderbooks_batch([cand.target_token_id, cand.opposite_token_id])
                live_t_book = live_books.get(cand.target_token_id)
                live_o_book = live_books.get(cand.opposite_token_id)

                live_safe, live_dispute = check_book_dispute_signals(
                    live_t_book,
                    live_o_book,
                    uma_status=cand.uma_status,
                    max_spread=self.cfg.max_spread,
                    max_opposite_best_bid=self.cfg.max_opposite_best_bid,
                )
                if not live_safe:
                    window_closed_count += 1
                    await self._log_skip_throttled(
                        reason="SKIP_WINDOW_CLOSED",
                        condition_id=cand.condition_id,
                        event_slug=cand.event_slug,
                        question=cand.question,
                        outcome=cand.target_outcome,
                        price=initial_quote.entry_vwap,
                        net_roi=initial_quote.net_roi,
                        volume_usd=cand.volume_usd,
                        details=f"RECHECK_3S_DISPUTE:{live_dispute}",
                        force=True,
                    )
                    continue

                live_quote = simulate_buy_bond(
                    live_t_book,
                    target_budget_usd=budget_cap,
                    min_position_usd=self.cfg.min_position_usd,
                    min_price=self.cfg.min_price,
                    max_price=self.cfg.max_price,
                    min_net_roi=self.cfg.min_net_roi,
                    max_spread=self.cfg.max_spread,
                    depth_buffer_multiplier=self.cfg.depth_buffer_multiplier,
                    fee_rate=cand.fee_rate,
                    fee_exponent=cand.fee_exponent,
                )
                if not live_quote.ok:
                    window_closed_count += 1
                    await self._log_skip_throttled(
                        reason="SKIP_WINDOW_CLOSED",
                        condition_id=cand.condition_id,
                        event_slug=cand.event_slug,
                        question=cand.question,
                        outcome=cand.target_outcome,
                        price=live_quote.entry_vwap or live_quote.best_ask or initial_quote.entry_vwap,
                        net_roi=live_quote.net_roi,
                        volume_usd=cand.volume_usd,
                        details=f"RECHECK_3S:{live_quote.reject_reason};ask={live_quote.best_ask:.4f};roi={live_quote.net_roi * 100:.2f}%",
                        force=True,
                    )
                    continue

                # Final defense-in-depth sports + deadline locks immediately BEFORE opening position (post-RECHECK_3S)
                exec_uma_status = cand.uma_status
                if cand.is_sports:
                    try:
                        fresh_gamma = await self.api.get_gamma_market_by_condition(cand.condition_id)
                    except PolymarketAPIError:
                        fresh_gamma = None
                    if isinstance(fresh_gamma, dict):
                        exec_uma_status = str(fresh_gamma.get("umaResolutionStatus") or "").strip().lower()
                        if is_uma_disputed(exec_uma_status):
                            window_closed_count += 1
                            await self._log_skip_throttled(
                                reason="SKIP_WINDOW_CLOSED",
                                condition_id=cand.condition_id,
                                event_slug=cand.event_slug,
                                question=cand.question,
                                outcome=cand.target_outcome,
                                price=live_quote.entry_vwap,
                                net_roi=live_quote.net_roi,
                                volume_usd=cand.volume_usd,
                                details=f"RECHECK_3S_DISPUTE:uma={exec_uma_status}",
                                force=True,
                            )
                            continue

                exec_sp_ok, exec_sp_detail = check_sports_proposed_guard(
                    is_sports=cand.is_sports,
                    uma_status=exec_uma_status,
                    sports_signal=cand.sports_signal,
                )
                if not exec_sp_ok:
                    await self._log_skip_throttled(
                        reason="SKIP_SPORTS_UNPROPOSED",
                        condition_id=cand.condition_id,
                        event_slug=cand.event_slug,
                        question=cand.question,
                        outcome=cand.target_outcome,
                        price=live_quote.entry_vwap,
                        net_roi=live_quote.net_roi,
                        volume_usd=cand.volume_usd,
                        details=f"RECHECK_3S_PRE_OPEN:{exec_sp_detail}",
                        force=True,
                    )
                    continue

                exec_now_utc = self._now_fn()
                exec_dl_ok, exec_dl_detail = is_deadline_reached_or_proposed(
                    end_date=cand.end_date,
                    uma_status=exec_uma_status,
                    now_utc=exec_now_utc,
                )
                if not exec_dl_ok:
                    await self._log_skip_throttled(
                        reason="SKIP_BEFORE_DEADLINE",
                        condition_id=cand.condition_id,
                        event_slug=cand.event_slug,
                        question=cand.question,
                        outcome=cand.target_outcome,
                        price=live_quote.entry_vwap,
                        net_roi=live_quote.net_roi,
                        volume_usd=cand.volume_usd,
                        details=f"PRE_OPEN:{exec_dl_detail}",
                        force=True,
                    )
                    continue

                # Open paper position atomically!
                pos_id, cash_after = await self.db.open_bond_position(
                    condition_id=cand.condition_id,
                    token_id=cand.target_token_id,
                    event_slug=cand.event_slug,
                    market_slug=cand.market_slug,
                    question=cand.question,
                    outcome=cand.target_outcome,
                    quote=live_quote,
                    fee_rate=cand.fee_rate,
                    fee_exponent=cand.fee_exponent,
                    source_url=verdict.source_url,
                    confidence=verdict.confidence,
                    dispute_risk=verdict.dispute_risk,
                    end_date=cand.end_date,
                )
                opened_count += 1
                logger.info(
                    "OPEN_BOND pos#%s %s | cost=$%.2f shares=%.2f vwap=%.4f fee=$%.4f net_roi=+%.2f%% conf=%.2f cash=$%.2f | '%s'",
                    pos_id,
                    cand.target_outcome,
                    live_quote.total_cost_usd,
                    live_quote.shares,
                    live_quote.entry_vwap,
                    live_quote.fee_usd,
                    live_quote.net_roi * 100.0,
                    verdict.confidence,
                    cash_after,
                    cand.question[:60],
                )

            # Cycle succeeded cleanly
            self._consecutive_api_errors = 0
            acct = await self.db.check_accounting()
            v_stats = await self.db.get_verification_stats()
            used_today = await self._get_vertex_daily_verifications(day_key)
            duration_ms = int((time.perf_counter() - t0) * 1000)

            summary = {
                "scanned_at": now_iso,
                "status": "ok",
                "duration_ms": duration_ms,
                "markets_scanned": len(raw_markets),
                "prefilter_candidates": len(candidates),
                "gamma_disputes_rejected": len(gamma_disputes),
                "sports_unproposed_rejected": len(sports_unproposed_rejects),
                "before_deadline_rejected": len(before_deadline_rejects),
                "book_passed_candidates": len(passed_book_stage),
                "verifications_live": verified_live,
                "verifications_cache_hits": cache_hits,
                "verifications_approved": approved_count,
                "verifications_total_cached": v_stats["total"],
                "verifications_approved_cached": v_stats["approved"],
                "verifications_high_risk_cached": v_stats["high_risk"],
                "verifications_not_confirmed_cached": v_stats["not_confirmed"],
                "vertex_errors": vertex_errors,
                "opened_positions": opened_count,
                "window_closed_recheck": window_closed_count,
                "resolved": resolved_count,
                "dispute_stops": dispute_stops,
                "early_exits": early_exits,
                "vertex_model": self.cfg.vertex.model,
                "vertex_verifications_today": used_today,
                "vertex_daily_limit": self.cfg.vertex.max_verifications_per_day,
                "accounting_ok": acct["accounting_ok"],
                "http_429_count": self.api.http_429_count,
            }
            await self.db.set_meta("last_scan_at", now_iso)
            await self.db.set_meta("last_scan_summary_json", json.dumps(summary))
            await self.db.set_meta("accounting_ok", "1" if acct["accounting_ok"] else "0")
            return summary

        except PolymarketAPIError as exc:
            self._consecutive_api_errors += 1
            logger.error("Polymarket API error (#%d): %s", self._consecutive_api_errors, exc)
            await self.check_kill_switch_and_watermarks(now_utc)
            return {
                "scanned_at": now_iso,
                "status": "api_error",
                "consecutive_api_errors": self._consecutive_api_errors,
                "error": str(exc)[:200],
            }
