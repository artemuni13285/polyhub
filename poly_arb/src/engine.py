"""Core arbitrage orchestration engine for sim_poly_arb (RECHECK_3S, risk caps, early exit, kill-switch)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Sequence

from .config import ArbConfig
from .db import ArbDB, utc_now_iso
from .negrisk_detector import discover_negrisk_candidates
from .orderbook import (
    BundleQuote,
    LegSellWalk,
    LegSpec,
    evaluate_arb_bundle,
    simulate_sell_shares,
)
from .pair_detector import build_pair_arb_spec
from .pair_discovery import extract_eligible_markets, generate_candidate_pairs
from .polymarket_api import (
    PolymarketAPIError,
    PolymarketArbClient,
    resolve_position_from_sources,
)
from .vertex_verifier import VertexPairVerifier, VertexVerifierError

logger = logging.getLogger("poly_arb.engine")


def compute_bundle_budget_cap(
    *,
    cash_usd: float,
    total_open_cost_usd: float,
    event_open_cost_usd: float,
    cfg: ArbConfig,
) -> float:
    """Compute exact capital budget cap for one arbitrage bundle under risk rules.

    - Per bundle: `<= 5%` of equity (`$100` at `$2,000`)
    - Per event/group: `<= 10%` of equity (`$200` at `$2,000`)
    - Total open exposure: `<= 70%` of equity (`$1,400` at `$2,000`)
    - Free cash reserve: `>= 30%` of equity (`$600` at `$2,000`)
    """
    equity = max(0.0, float(cash_usd) + float(total_open_cost_usd))
    per_bundle = equity * cfg.max_bundle_equity_pct
    event_rem = max(0.0, equity * cfg.max_event_exposure_pct - float(event_open_cost_usd))
    total_rem = max(0.0, equity * cfg.max_total_exposure_pct - float(total_open_cost_usd))
    cash_avail = max(0.0, float(cash_usd) - equity * cfg.min_cash_reserve_pct)
    return max(0.0, min(per_bundle, event_rem, total_rem, cash_avail))


class ArbEngine:
    """Paper-mode arbitrage engine coordinating NegRisk + Logical Pair detectors with RECHECK_3S."""

    def __init__(
        self,
        *,
        cfg: ArbConfig,
        db: ArbDB,
        api: PolymarketArbClient,
        verifier: VertexPairVerifier,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.api = api
        self.verifier = verifier
        self._sleep = sleep_fn
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._last_discovery_ts: float = 0.0
        self._consecutive_api_errors: int = 0
        self._skip_throttle: dict[tuple[str, str], float] = {}

    def _should_log_skip(self, group_key: str, reason: str, *, always_log: bool = False) -> bool:
        if always_log or reason in ("SKIP_WINDOW_CLOSED", "SKIP_VERTEX_REJECTED"):
            return True
        now_m = time.monotonic()
        k = (group_key, reason)
        prev = self._skip_throttle.get(k, 0.0)
        if now_m - prev < float(self.cfg.skip_throttle_seconds):
            return False
        self._skip_throttle[k] = now_m
        return True

    async def _get_vertex_daily_calls(self, day_key: str) -> int:
        saved_day = await self.db.get_meta("vertex_day_key")
        if saved_day != day_key:
            await self.db.set_meta("vertex_day_key", day_key)
            await self.db.set_meta("vertex_calls_today", "0")
            await self.db.set_meta("vertex_tokens_in_today", "0")
            await self.db.set_meta("vertex_tokens_out_today", "0")
            return 0
        raw = await self.db.get_meta("vertex_calls_today")
        try:
            return int(raw or 0)
        except ValueError:
            return 0

    async def _increment_vertex_usage(self, day_key: str, tokens_in: int, tokens_out: int) -> int:
        cur = await self._get_vertex_daily_calls(day_key)
        nxt = cur + 1
        tin = int((await self.db.get_meta("vertex_tokens_in_today")) or 0) + max(0, int(tokens_in))
        tout = int((await self.db.get_meta("vertex_tokens_out_today")) or 0) + max(0, int(tokens_out))
        await self.db.set_meta("vertex_calls_today", str(nxt))
        await self.db.set_meta("vertex_tokens_in_today", str(tin))
        await self.db.set_meta("vertex_tokens_out_today", str(tout))
        return nxt

    # ------------------------------------------------------------------
    # Kill-switch & daily equity reset
    # ------------------------------------------------------------------

    async def check_kill_switch_and_watermarks(self, now_utc: datetime) -> tuple[bool, str | None]:
        state = await self.db.get_bot_state()
        if state is None:
            return False, "missing_bot_state"

        open_cost, _ = await self.db.get_exposure_summary()
        equity = float(state["cash_usd"]) + open_cost
        peak = max(float(state["peak_equity_usd"]), equity)

        day_key = now_utc.strftime("%Y-%m-%d")
        prev_day = await self.db.get_meta("daily_reset_date")
        daily_start = float(state["daily_start_equity_usd"])
        if prev_day != day_key:
            daily_start = equity
            await self.db.set_meta("daily_reset_date", day_key)
            await self.db.update_equity_watermarks(peak_equity_usd=peak, daily_start_equity_usd=daily_start)
        elif peak > float(state["peak_equity_usd"]) + 1e-6:
            await self.db.update_equity_watermarks(peak_equity_usd=peak)

        if not bool(state.get("is_active", 0)):
            return False, str(state.get("pause_reason") or "paused")

        if daily_start > 0.0:
            daily_dd = (daily_start - equity) / daily_start
            if daily_dd >= self.cfg.kill_switch.max_daily_loss_pct:
                reason = f"kill_switch_daily_loss ({daily_dd * 100:.1f}%)"
                await self.db.set_bot_active(False, reason)
                logger.error("KILL SWITCH TRIGGERED: %s", reason)
                return False, reason

        if peak > 0.0:
            total_dd = (peak - equity) / peak
            if total_dd >= self.cfg.kill_switch.max_drawdown_pct:
                reason = f"kill_switch_max_drawdown ({total_dd * 100:.1f}%)"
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
    # Resolution & Early Exit (`ARB_EARLY_EXIT`)
    # ------------------------------------------------------------------

    async def process_resolutions(self) -> int:
        open_positions = await self.db.get_open_positions()
        if not open_positions:
            return 0

        resolved_count = 0
        clob_cache: dict[str, dict[str, Any] | None] = {}
        gamma_cache: dict[str, dict[str, Any] | None] = {}

        for pos in open_positions:
            cid = str(pos["condition_id"])
            if cid not in clob_cache:
                try:
                    clob_cache[cid] = await self.api.get_clob_market(cid)
                except PolymarketAPIError:
                    clob_cache[cid] = None
            clob_m = clob_cache[cid]

            ok, px, note = resolve_position_from_sources(
                clob_m, None, str(pos["token_id"]), str(pos["side"])
            )
            if not ok:
                if cid not in gamma_cache:
                    try:
                        gamma_cache[cid] = await self.api.get_gamma_market_for_resolution(cid)
                    except PolymarketAPIError:
                        gamma_cache[cid] = None
                ok, px, note = resolve_position_from_sources(
                    clob_m, gamma_cache[cid], str(pos["token_id"]), str(pos["side"])
                )

            if ok and px is not None:
                payout, pnl, cash_after = await self.db.resolve_position(
                    position=pos,
                    settlement_price=px,
                    note=f"group={pos['arb_group_id']};{note}",
                )
                resolved_count += 1
                logger.info(
                    "RESOLVE pos#%s group=%s side=%s px=%.2f payout=$%.2f pnl=%+.2f cash=$%.2f",
                    pos["id"],
                    pos["arb_group_id"],
                    pos["side"],
                    px,
                    payout,
                    pnl,
                    cash_after,
                )
        return resolved_count

    async def process_early_exits(self) -> int:
        if not self.cfg.early_exit_enabled:
            return 0

        open_groups = await self.db.get_open_groups()
        if not open_groups:
            return 0

        exited_groups = 0
        for grp in open_groups:
            gid = str(grp["arb_group_id"])
            legs = await self.db.get_positions_for_group(gid)
            open_legs = [p for p in legs if str(p.get("status")) == "OPEN"]
            # Only early-exit when all legs of the group are still OPEN (keep hedge intact)
            if not open_legs or len(open_legs) != len(legs):
                continue

            token_ids = [str(p["token_id"]) for p in open_legs]
            books = await self.api.get_orderbooks_batch(token_ids)

            leg_sells: list[tuple[dict[str, Any], LegSellWalk]] = []
            all_ok = True
            total_net_exit = 0.0
            total_cost = 0.0
            for pos in open_legs:
                shares = float(pos["shares"])
                walk = simulate_sell_shares(
                    books.get(str(pos["token_id"])),
                    shares,
                    fee_rate=float(pos.get("fee_rate", self.cfg.default_fee_rate)),
                    fee_exponent=float(pos.get("fee_exponent", self.cfg.default_fee_exponent)),
                )
                if not walk.ok:
                    all_ok = False
                    break
                total_net_exit += walk.net_payout_usd
                total_cost += float(pos["cost_usd"])
                leg_sells.append((pos, walk))

            if not all_ok or not leg_sells:
                continue

            shares_per_leg = float(grp["shares_per_leg"])
            if shares_per_leg <= 0.0:
                continue
            net_bid_per_set = total_net_exit / shares_per_leg
            guaranteed_min_profit = max(0.0, shares_per_leg * float(grp["guaranteed_min_payout_per_set"]) - total_cost)
            current_profit = total_net_exit - total_cost

            meets_capture = guaranteed_min_profit > 0.0 and current_profit >= (
                self.cfg.early_exit_profit_capture_ratio * guaranteed_min_profit
            )
            meets_bid_floor = net_bid_per_set >= self.cfg.early_exit_min_set_bid

            if current_profit > 0.0 and (meets_capture or meets_bid_floor):
                reason_tag = "set_bid>=1.01" if meets_bid_floor else "capture>=90pct"
                note = (
                    f"ARB_EARLY_EXIT;group={gid};reason={reason_tag};"
                    f"net_bid_set={net_bid_per_set:.4f};profit={current_profit:+.2f}"
                )
                payout, pnl, cash_after = await self.db.close_group_early_exit(
                    arb_group_id=gid,
                    leg_sells=leg_sells,
                    note=note,
                )
                exited_groups += 1
                logger.info(
                    "ARB_EARLY_EXIT group=%s (%s) net_bid_set=%.4f payout=$%.2f pnl=%+.2f cash=$%.2f",
                    gid,
                    reason_tag,
                    net_bid_per_set,
                    payout,
                    pnl,
                    cash_after,
                )
        return exited_groups

    # ------------------------------------------------------------------
    # Background Pair Discovery & Vertex AI Verification (every 60m)
    # ------------------------------------------------------------------

    async def run_pair_discovery(
        self,
        events: Sequence[dict[str, Any]],
        *,
        now_utc: datetime,
        force: bool = False,
    ) -> dict[str, Any]:
        now_m = time.monotonic()
        if (
            not force
            and self._last_discovery_ts > 0.0
            and (now_m - self._last_discovery_ts) < float(self.cfg.pair_discovery_interval_seconds)
        ):
            return {"ran": False, "eligible_markets": 0, "candidates_new": 0, "verified": 0, "accepted": 0, "rejected": 0}

        self._last_discovery_ts = now_m
        day_key = now_utc.strftime("%Y-%m-%d")

        eligible = extract_eligible_markets(
            events,
            now_utc=now_utc,
            min_liquidity_usd=self.cfg.min_pair_market_liquidity_usd,
            min_hours_to_expiry=self.cfg.min_hours_to_expiry,
            max_days_to_expiry=self.cfg.max_days_to_expiry,
            default_fee_rate=self.cfg.default_fee_rate,
            default_fee_exponent=self.cfg.default_fee_exponent,
        )
        cached_keys = await self.db.get_cached_pair_keys()
        candidates = generate_candidate_pairs(
            eligible,
            cached_pair_keys=cached_keys,
            max_pairs=self.cfg.vertex.max_pairs_per_cycle,
        )

        verified = 0
        accepted = 0
        rejected = 0
        errors = 0

        if not self.verifier.is_configured:
            logger.warning("Vertex pair verifier not configured (%s); skipping LLM pair check", self.verifier.status_detail)
            return {
                "ran": True,
                "vertex_status": self.verifier.status_detail,
                "eligible_markets": len(eligible),
                "candidates_new": len(candidates),
                "verified": 0,
                "accepted": 0,
                "rejected": 0,
                "errors": 0,
            }

        for pair in candidates:
            used_today = await self._get_vertex_daily_calls(day_key)
            if used_today >= self.cfg.vertex.max_calls_per_day:
                logger.info("Vertex daily budget reached (%d/%d); deferring remaining pairs", used_today, self.cfg.vertex.max_calls_per_day)
                break

            # Double-check cache before calling Vertex AI (idempotency guarantee)
            if await self.db.get_pair_by_key(pair.pair_key) is not None:
                continue

            try:
                res = await self.verifier.verify_pair(pair)
            except VertexVerifierError as exc:
                errors += 1
                logger.warning("Vertex verify_pair failed for %s: %s", pair.pair_key[:24], exc)
                continue

            await self._increment_vertex_usage(day_key, res.tokens_in, res.tokens_out)
            verified += 1

            is_ok = res.is_accepted and res.confidence >= self.cfg.vertex.min_confidence
            ma = pair.market_a
            mb = pair.market_b
            await self.db.save_verified_pair(
                pair_key=pair.pair_key,
                condition_id_a=ma.condition_id,
                condition_id_b=mb.condition_id,
                question_a=ma.question,
                question_b=mb.question,
                event_slug_a=ma.event_slug,
                event_slug_b=mb.event_slug,
                yes_token_a=ma.yes_token_id,
                no_token_a=ma.no_token_id,
                yes_token_b=mb.yes_token_id,
                no_token_b=mb.no_token_id,
                end_date_a=ma.end_date,
                end_date_b=mb.end_date,
                fee_rate_a=ma.fee_rate,
                fee_exp_a=ma.fee_exponent,
                fee_rate_b=mb.fee_rate,
                fee_exp_b=mb.fee_exponent,
                relation_type=res.relation_type,
                strict_entailment=is_ok,
                same_oracle=res.same_oracle,
                confidence=res.confidence,
                reason=res.reason,
                model_name=res.model_name,
                tokens_in=res.tokens_in,
                tokens_out=res.tokens_out,
            )

            if is_ok:
                accepted += 1
                logger.info(
                    "VERTEX_PAIR_CONFIRMED rel=%s conf=%.2f | A='%s' | B='%s' | reason=%s",
                    res.relation_type,
                    res.confidence,
                    ma.question[:60],
                    mb.question[:60],
                    res.reason[:100],
                )
            else:
                rejected += 1
                await self.db.log_skipped_signal(
                    reason="SKIP_VERTEX_REJECTED",
                    strategy_kind="IMPLICATION_PAIR",
                    arb_group_key=f"PAIR:{pair.pair_key[:32]}",
                    title=f"{ma.question[:80]} / {mb.question[:80]}",
                    cost_per_set=None,
                    net_edge=None,
                    min_depth_usd=round(min(ma.liquidity_usd, mb.liquidity_usd), 2),
                    days_to_expiry=round(max(ma.days_to_expiry, mb.days_to_expiry), 2),
                    note=f"rel={res.relation_type};strict={res.strict_entailment};oracle={res.same_oracle};conf={res.confidence:.2f};{res.reason}",
                )

        await self.db.set_meta("last_pair_discovery_at", utc_now_iso())
        return {
            "ran": True,
            "vertex_status": self.verifier.status_detail,
            "eligible_markets": len(eligible),
            "candidates_new": len(candidates),
            "verified": verified,
            "accepted": accepted,
            "rejected": rejected,
            "errors": errors,
        }

    # ------------------------------------------------------------------
    # RECHECK_3S Execution Pipeline
    # ------------------------------------------------------------------

    async def evaluate_and_execute_bundle(
        self,
        *,
        strategy_kind: str,
        arb_group_key: str,
        title: str,
        event_slug: str,
        legs: Sequence[LegSpec],
        days_to_expiry: float,
        max_payout_per_set: float,
        initial_books: dict[str, dict[str, Any] | None],
        pair_id: int | None = None,
        note: str = "",
    ) -> tuple[bool, str]:
        """Evaluate initial books, run mandatory RECHECK_3S with fresh CLOB books, and open atomically."""
        if await self.db.has_open_group_key(arb_group_key):
            return False, "already_open"

        state = await self.db.get_bot_state()
        if state is None or not bool(state.get("is_active", 0)):
            return False, "bot_paused"

        total_open, by_event = await self.db.get_exposure_summary()
        event_open = by_event.get(event_slug, 0.0)
        budget_cap = compute_bundle_budget_cap(
            cash_usd=float(state["cash_usd"]),
            total_open_cost_usd=total_open,
            event_open_cost_usd=event_open,
            cfg=self.cfg,
        )

        # 1. Initial evaluation
        q1 = evaluate_arb_bundle(
            legs,
            initial_books,
            days_to_expiry=days_to_expiry,
            budget_cap_usd=budget_cap,
            min_bundle_usd=self.cfg.min_bundle_usd,
            depth_buffer_multiplier=self.cfg.depth_buffer_multiplier,
            max_leg_slippage_abs=self.cfg.max_leg_slippage_abs,
            max_cost_per_set_short=self.cfg.max_cost_per_set_short,
            short_horizon_days=self.cfg.short_horizon_days,
            min_edge_long=self.cfg.min_edge_long,
            min_apy_long_pct=self.cfg.min_apy_long_pct,
        )
        if not q1.ok:
            if self._should_log_skip(arb_group_key, q1.skip_reason):
                await self.db.log_skipped_signal(
                    reason=q1.skip_reason,
                    strategy_kind=strategy_kind,
                    arb_group_key=arb_group_key,
                    title=title,
                    cost_per_set=q1.cost_per_set or None,
                    net_edge=q1.net_edge,
                    min_depth_usd=q1.min_depth_usd,
                    days_to_expiry=round(days_to_expiry, 2),
                    note=q1.detail,
                )
            return False, q1.skip_reason

        # 2. Mandatory RECHECK_3S anti-HFT realism pause & fresh orderbook sweep
        logger.info(
            "RECHECK_3S_START kind=%s key=%s init_cost=%.4f init_edge=%.2f%% shares=%.2f waiting=%.1fs",
            strategy_kind,
            arb_group_key,
            q1.cost_per_set,
            q1.net_edge * 100.0,
            q1.shares,
            self.cfg.recheck_delay_seconds,
        )
        if self.cfg.recheck_delay_seconds > 0.0:
            await self._sleep(self.cfg.recheck_delay_seconds)

        fresh_books = await self.api.get_orderbooks_batch([leg.token_id for leg in legs])

        # Re-read state/exposure in case anything changed
        state2 = await self.db.get_bot_state()
        if state2 is None or not bool(state2.get("is_active", 0)):
            return False, "bot_paused_during_recheck"
        total_open2, by_event2 = await self.db.get_exposure_summary()
        budget_cap2 = compute_bundle_budget_cap(
            cash_usd=float(state2["cash_usd"]),
            total_open_cost_usd=total_open2,
            event_open_cost_usd=by_event2.get(event_slug, 0.0),
            cfg=self.cfg,
        )

        q2 = evaluate_arb_bundle(
            legs,
            fresh_books,
            days_to_expiry=days_to_expiry,
            budget_cap_usd=budget_cap2,
            min_bundle_usd=self.cfg.min_bundle_usd,
            depth_buffer_multiplier=self.cfg.depth_buffer_multiplier,
            max_leg_slippage_abs=self.cfg.max_leg_slippage_abs,
            max_cost_per_set_short=self.cfg.max_cost_per_set_short,
            short_horizon_days=self.cfg.short_horizon_days,
            min_edge_long=self.cfg.min_edge_long,
            min_apy_long_pct=self.cfg.min_apy_long_pct,
        )
        if not q2.ok:
            recheck_note = (
                f"recheck_3s_failed={q2.skip_reason};init_cost={q1.cost_per_set:.4f};"
                f"recheck_cost={q2.cost_per_set:.4f};init_edge={q1.net_edge * 100:.2f}%;"
                f"recheck_edge={q2.net_edge * 100:.2f}%;{q2.detail}"
            )
            await self.db.log_skipped_signal(
                reason="SKIP_WINDOW_CLOSED",
                strategy_kind=strategy_kind,
                arb_group_key=arb_group_key,
                title=title,
                cost_per_set=q2.cost_per_set or q1.cost_per_set,
                net_edge=q2.net_edge,
                min_depth_usd=q2.min_depth_usd,
                days_to_expiry=round(days_to_expiry, 2),
                note=recheck_note,
            )
            logger.info("SKIP_WINDOW_CLOSED kind=%s key=%s %s", strategy_kind, arb_group_key, recheck_note)
            return False, "SKIP_WINDOW_CLOSED"

        # 3. Window survived 3.0s -> open all legs atomically
        gid, pos_ids, cash_after = await self.db.open_arb_bundle_atomic(
            strategy_kind=strategy_kind,
            arb_group_key=arb_group_key,
            title=title,
            event_slug=event_slug,
            quote=q2,
            max_payout_per_set=max_payout_per_set,
            pair_id=pair_id,
            note=f"recheck_3s=ok;depth_ratio={q2.min_depth_ratio:.2f}x" + (f";{note}" if note else ""),
        )
        logger.info(
            "ARB_OPENED group=%s kind=%s legs=%d shares=%.2f cost_set=%.4f edge=%.2f%% apy=%.1f%% total=$%.2f cash=$%.2f",
            gid,
            strategy_kind,
            len(pos_ids),
            q2.shares,
            q2.cost_per_set,
            q2.net_edge * 100.0,
            q2.apy_pct,
            q2.total_cost_usd,
            cash_after,
        )
        return True, gid

    # ------------------------------------------------------------------
    # Full Single Scan Cycle
    # ------------------------------------------------------------------

    async def run_once(self, *, force_pair_discovery: bool = False) -> dict[str, Any]:
        now = self._now_fn()
        t0 = time.perf_counter()

        # 1. Always process resolutions & early exits even if paused
        resolved_cnt = 0
        early_exit_cnt = 0
        try:
            resolved_cnt = await self.process_resolutions()
            early_exit_cnt = await self.process_early_exits()
        except PolymarketAPIError as exc:
            self._consecutive_api_errors += 1
            logger.warning("Lifecycle API error (%d): %s", self._consecutive_api_errors, exc)

        # 2. Check kill-switch & watermarks
        active_ok, pause_reason = await self.check_kill_switch_and_watermarks(now)
        acct = await self.db.check_accounting()
        await self.db.set_meta("accounting_ok", "1" if acct.get("accounting_ok") else "0")

        if not active_ok:
            summary = {
                "scanned_at": utc_now_iso(),
                "status": "paused",
                "pause_reason": pause_reason,
                "resolved": resolved_cnt,
                "early_exits": early_exit_cnt,
                "accounting_ok": bool(acct.get("accounting_ok")),
                "http_429_count": self.api.http_429_count,
            }
            await self.db.set_meta("last_scan_at", summary["scanned_at"])
            await self.db.set_meta("last_scan_summary_json", json.dumps(summary, ensure_ascii=False))
            return summary

        # 3. Fetch active events (<= 30 days, highest liquidity)
        try:
            events = await self.api.fetch_active_events(
                max_days_to_expiry=self.cfg.max_days_to_expiry,
                max_pages=self.cfg.max_events_pages,
                limit=self.cfg.events_per_page,
                now_utc=now,
            )
            self._consecutive_api_errors = 0
        except PolymarketAPIError as exc:
            self._consecutive_api_errors += 1
            logger.error("Gamma fetch_active_events failed (%d): %s", self._consecutive_api_errors, exc)
            await self.check_kill_switch_and_watermarks(now)
            return {
                "scanned_at": utc_now_iso(),
                "status": "api_error",
                "error": str(exc)[:200],
                "consecutive_api_errors": self._consecutive_api_errors,
                "accounting_ok": bool(acct.get("accounting_ok")),
                "http_429_count": self.api.http_429_count,
            }

        # 4. Background pair discovery + Vertex AI verification (once per 60m)
        discovery_info = await self.run_pair_discovery(
            events,
            now_utc=now,
            force=force_pair_discovery,
        )

        # 5. Detector A: NegRisk complete-partition baskets
        negrisk_cands, negrisk_stats = discover_negrisk_candidates(
            events,
            now_utc=now,
            min_outcomes=self.cfg.negrisk_min_outcomes,
            max_outcomes=self.cfg.negrisk_max_outcomes,
            min_hours_to_expiry=self.cfg.min_hours_to_expiry,
            max_days_to_expiry=self.cfg.max_days_to_expiry,
            gamma_sum_prefilter=self.cfg.negrisk_gamma_sum_prefilter,
            default_fee_rate=self.cfg.default_fee_rate,
            default_fee_exponent=self.cfg.default_fee_exponent,
        )

        # 6. Detector B: Confirmed active logical pairs (A => B and MUTEX)
        confirmed_pairs = await self.db.get_confirmed_active_pairs(min_confidence=self.cfg.vertex.min_confidence)
        pair_specs = []
        for prow in confirmed_pairs:
            spec, reason = build_pair_arb_spec(
                prow,
                now_utc=now,
                min_hours_to_expiry=self.cfg.min_hours_to_expiry,
                max_days_to_expiry=self.cfg.max_days_to_expiry,
            )
            if spec is None:
                if reason == "expired_or_too_close":
                    await self.db.deactivate_pair(int(prow["id"]))
                continue
            pair_specs.append(spec)

        # Batch fetch ALL needed CLOB orderbooks in minimal HTTP requests
        all_token_ids: list[str] = []
        for cand in negrisk_cands[:25]:
            all_token_ids.extend(leg.token_id for leg in cand.legs)
        for pspec in pair_specs:
            all_token_ids.extend(leg.token_id for leg in pspec.legs)

        books_map: dict[str, dict[str, Any] | None] = {}
        if all_token_ids:
            try:
                books_map = await self.api.get_orderbooks_batch(all_token_ids)
                self._consecutive_api_errors = 0
            except PolymarketAPIError as exc:
                self._consecutive_api_errors += 1
                logger.warning("CLOB batch orderbooks failed (%d): %s", self._consecutive_api_errors, exc)

        opened_bundles = 0
        negrisk_checked = 0
        pairs_checked = 0
        window_closed_cnt = 0

        # Evaluate Detector B (confirmed logical pairs) first
        for pspec in pair_specs:
            if opened_bundles >= self.cfg.max_new_bundles_per_cycle:
                break
            pairs_checked += 1
            opened, outcome = await self.evaluate_and_execute_bundle(
                strategy_kind=pspec.strategy_kind,
                arb_group_key=pspec.arb_group_key,
                title=pspec.title,
                event_slug=pspec.event_slug,
                legs=pspec.legs,
                days_to_expiry=pspec.days_to_expiry,
                max_payout_per_set=pspec.max_payout_per_set,
                initial_books=books_map,
                pair_id=pspec.pair_id,
                note=f"rel={pspec.relation_type}",
            )
            if opened:
                opened_bundles += 1
            elif outcome == "SKIP_WINDOW_CLOSED":
                window_closed_cnt += 1

        # Evaluate Detector A (NegRisk complete baskets)
        for cand in negrisk_cands[:25]:
            if opened_bundles >= self.cfg.max_new_bundles_per_cycle:
                break
            negrisk_checked += 1
            opened, outcome = await self.evaluate_and_execute_bundle(
                strategy_kind="NEGRISK_BASKET",
                arb_group_key=cand.arb_group_key,
                title=cand.event_title,
                event_slug=cand.event_slug,
                legs=cand.legs,
                days_to_expiry=cand.days_to_expiry,
                max_payout_per_set=1.0,
                initial_books=books_map,
                note=f"outcomes={len(cand.legs)};gamma_sum={cand.gamma_yes_sum:.4f}",
            )
            if opened:
                opened_bundles += 1
            elif outcome == "SKIP_WINDOW_CLOSED":
                window_closed_cnt += 1

        # Final accounting & telemetry persistence
        acct = await self.db.check_accounting()
        await self.db.set_meta("accounting_ok", "1" if acct.get("accounting_ok") else "0")
        pair_stats = await self.db.get_pairs_stats()
        day_key = now.strftime("%Y-%m-%d")
        vertex_calls_today = await self._get_vertex_daily_calls(day_key)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        summary = {
            "scanned_at": utc_now_iso(),
            "status": "ok",
            "duration_ms": elapsed_ms,
            "events_scanned": len(events),
            "negrisk_events": negrisk_stats.get("negrisk_events", 0),
            "negrisk_valid_complete": negrisk_stats.get("valid_complete", 0),
            "negrisk_checked": negrisk_checked,
            "pairs_total_cached": pair_stats["total"],
            "pairs_confirmed_active": pair_stats["confirmed_active"],
            "pairs_rejected_cached": pair_stats["rejected_total"],
            "pairs_checked": pairs_checked,
            "discovery": discovery_info,
            "opened_bundles": opened_bundles,
            "window_closed_recheck": window_closed_cnt,
            "resolved": resolved_cnt,
            "early_exits": early_exit_cnt,
            "vertex_model": self.cfg.vertex.model,
            "vertex_calls_today": vertex_calls_today,
            "vertex_daily_limit": self.cfg.vertex.max_calls_per_day,
            "accounting_ok": bool(acct.get("accounting_ok")),
            "http_429_count": self.api.http_429_count,
        }
        await self.db.set_meta("last_scan_at", summary["scanned_at"])
        await self.db.set_meta("last_scan_summary_json", json.dumps(summary, ensure_ascii=False))
        return summary
