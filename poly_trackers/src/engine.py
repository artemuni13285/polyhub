"""Core trading engine for sim_poly_trackers (Negative Binomial count markets + XTracker oracle)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .buckets import (
    ParsedBucketMarket,
    extract_slug_from_market_link,
    parse_and_validate_event_buckets,
    parse_iso_utc,
    validate_window_alignment,
)
from .config import TrackersConfig
from .db import TrackersDB, utc_now_iso
from .model import (
    CountBucketBounds,
    HourlyIntensityProfile,
    WindowForecast,
    calibrate_hourly_profile,
    forecast_window,
)
from .orderbook import (
    TrackerBuyQuote,
    compute_kelly_stake_usd,
    parse_orderbook_side,
    simulate_buy_tracker,
    simulate_sell_shares,
)
from .tracker_client import TrackersAPIClient

logger = logging.getLogger("poly_trackers.engine")


@dataclass(slots=True)
class _CandidateSignal:
    event_slug: str
    event_title: str
    tracker_key: str
    bucket: ParsedBucketMarket
    side: str  # "YES" | "NO"
    token_id: str
    entry_kind: str  # "PROB" | "DEAD_NO"
    model_prob: float
    min_edge: float
    min_price: float
    max_price: float
    is_dead_no: bool
    initial_quote: TrackerBuyQuote
    current_count: int
    hours_remaining: float


class TrackersEngine:
    """Deterministic count-tracker trading engine with NegBin ET profile, RECHECK_3S & TRACKER_TP."""

    def __init__(
        self,
        *,
        config: TrackersConfig,
        db: TrackersDB,
        client: TrackersAPIClient,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.cfg = config
        self.db = db
        self.client = client
        self._sleep = sleep_fn
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        # Per-handle calibrated hourly intensity profile cache: handle_lower -> (fetched_at_utc, profile)
        self._profile_cache: dict[str, tuple[datetime, HourlyIntensityProfile]] = {}
        # Throttle skipped_signals writes: (reason, event_slug, cid, side) -> monotonic_ts
        self._skip_throttle: dict[tuple[str, str, str, str], float] = {}
        # Per-event TRACKER_TP cooldown timestamps (UTC)
        self._last_tp_by_event: dict[str, datetime] = {}
        self._consecutive_api_errors: int = 0

    def _now_utc(self) -> datetime:
        return self._now_fn().astimezone(timezone.utc)

    async def _log_skip_throttled(
        self,
        *,
        reason: str,
        event_slug: str = "",
        tracker_key: str = "",
        condition_id: str = "",
        bucket_label: str = "",
        question: str = "",
        side: str = "",
        price: float | None = None,
        model_prob: float | None = None,
        net_edge: float | None = None,
        details: str = "",
        bypass_throttle: bool = False,
    ) -> None:
        key = (reason, event_slug, condition_id, side)
        now_mono = time.monotonic()
        if not bypass_throttle:
            last = self._skip_throttle.get(key)
            if last is not None and (now_mono - last) < self.cfg.skip_throttle_seconds:
                return
        self._skip_throttle[key] = now_mono
        await self.db.log_skip(
            reason=reason,
            event_slug=event_slug,
            tracker_key=tracker_key,
            condition_id=condition_id,
            bucket_label=bucket_label,
            question=question,
            side=side,
            price=price,
            model_prob=model_prob,
            net_edge=net_edge,
            details=details,
        )

    async def _get_or_refresh_profile(self, handle: str, now_utc: datetime) -> HourlyIntensityProfile:
        key = handle.strip().lower()
        cached = self._profile_cache.get(key)
        if cached is not None:
            fetched_at, prof = cached
            age_h = (now_utc - fetched_at).total_seconds() / 3600.0
            if age_h < self.cfg.history_refresh_hours:
                return prof

        hist_start = now_utc - timedelta(days=self.cfg.history_lookback_days)
        posts = await self.client.fetch_user_posts(handle, start_utc=hist_start, end_utc=now_utc)
        prof = calibrate_hourly_profile(
            posts,
            tracker_key=handle,
            history_start_utc=hist_start,
            history_end_utc=now_utc,
        )
        self._profile_cache[key] = (now_utc, prof)
        logger.info(
            "Calibrated profile @%s: posts=%d over %.1fd | rate=%.2f/h | daily_k=%.2f",
            handle,
            prof.sample_posts,
            prof.history_days,
            prof.overall_hourly_rate,
            prof.daily_dispersion_k,
        )
        return prof

    # ------------------------------------------------------------------
    # Kill-Switch & Watermarks
    # ------------------------------------------------------------------

    async def _check_kill_switch_and_watermarks(self, now_utc: datetime) -> tuple[bool, float]:
        state = await self.db.get_bot_state()
        cash = float(state.get("cash_usd", 0.0))
        open_cost, _, _ = await self.db.get_open_exposure_stats()
        equity = round(cash + open_cost, 4)

        today_str = now_utc.strftime("%Y-%m-%d")
        peak = max(float(state.get("peak_equity_usd", equity)), equity)
        daily_reset_date = str(state.get("daily_reset_date") or "")
        daily_start = float(state.get("daily_start_equity_usd", equity))
        if daily_reset_date != today_str:
            daily_start = equity
            daily_reset_date = today_str

        await self.db.update_watermarks(
            peak_equity_usd=peak,
            daily_start_equity_usd=daily_start,
            daily_reset_date=daily_reset_date,
        )

        # Preserve manual / SHELF pause reason without overwriting it on passive resolution drawdown
        if not bool(int(state.get("is_active", 1))):
            return False, equity

        # Evaluate Kill-Switch limits
        if daily_start > 0.0:
            daily_loss_pct = (daily_start - equity) / daily_start
            if daily_loss_pct >= self.cfg.kill_switch.max_daily_loss_pct:
                reason = f"KILL_SWITCH_DAILY_LOSS ({daily_loss_pct * 100:.1f}%)"
                await self.db.set_bot_active(False, reason)
                logger.error("Kill-switch triggered: %s", reason)
                return False, equity

        if peak > 0.0:
            drawdown_pct = (peak - equity) / peak
            if drawdown_pct >= self.cfg.kill_switch.max_drawdown_pct:
                reason = f"KILL_SWITCH_DRAWDOWN ({drawdown_pct * 100:.1f}%)"
                await self.db.set_bot_active(False, reason)
                logger.error("Kill-switch triggered: %s", reason)
                return False, equity

        if self._consecutive_api_errors >= self.cfg.kill_switch.max_consecutive_api_errors:
            reason = f"KILL_SWITCH_API_ERRORS ({self._consecutive_api_errors})"
            await self.db.set_bot_active(False, reason)
            logger.error("Kill-switch triggered: %s", reason)
            return False, equity

        return bool(int(state.get("is_active", 1))), equity

    # ------------------------------------------------------------------
    # Position Lifecycle: Resolutions & Model Take-Profit (`TRACKER_TP`)
    # ------------------------------------------------------------------

    async def process_resolutions(self) -> int:
        open_positions = await self.db.get_open_positions()
        resolved_count = 0
        for pos in open_positions:
            try:
                settle_px = await self.client.fetch_market_resolution(
                    str(pos["condition_id"]),
                    str(pos["token_id"]),
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Resolution check failed for %s: %s", pos["condition_id"], exc)
                continue
            if settle_px is None:
                continue
            payout, pnl, cash_after = await self.db.resolve_position(
                position=pos,
                settlement_price=settle_px,
                note=f"RESOLVE;bucket={pos.get('bucket_label')};side={pos.get('side')};settle={settle_px:.2f}",
            )
            resolved_count += 1
            logger.info(
                "Resolved %s [%s %s]: settle=%.2f payout=$%.2f pnl=$%+.2f cash=$%.2f",
                pos.get("event_slug"),
                pos.get("bucket_label"),
                pos.get("side"),
                settle_px,
                payout,
                pnl,
                cash_after,
            )
        return resolved_count

    async def process_take_profits(
        self,
        live_forecasts_by_event: dict[str, WindowForecast],
        books_by_token: dict[str, dict[str, Any]],
        *,
        now_utc: datetime | None = None,
    ) -> int:
        """Close open positions early (`TRACKER_TP`) when net bid >= p_model_now + 3% AND net profit >= +5%."""
        if not self.cfg.tp_enabled:
            return 0
        tp_now = now_utc or self._now_utc()
        tp_now_iso = tp_now.strftime("%Y-%m-%dT%H:%M:%SZ")
        open_positions = await self.db.get_open_positions()
        closed_count = 0
        for pos in open_positions:
            slug = str(pos.get("event_slug") or "").strip()
            fc = live_forecasts_by_event.get(slug)
            if fc is None:
                continue
            b_label = str(pos.get("bucket_label") or "").strip()
            p_yes_now = fc.bucket_probs.get(b_label)
            if p_yes_now is None:
                continue
            side = str(pos.get("side") or "YES").strip().upper()
            p_model_now = p_yes_now if side == "YES" else (1.0 - p_yes_now)

            tid = str(pos.get("token_id") or "").strip()
            book = books_by_token.get(tid)
            if book is None:
                book = await self.client.fetch_clob_book(tid)
            if book is None:
                continue

            sell_quote = simulate_sell_shares(
                book,
                float(pos["shares"]),
                fee_rate=float(pos.get("fee_rate", self.cfg.default_fee_rate)),
                fee_exponent=float(pos.get("fee_exponent", self.cfg.default_fee_exponent)),
            )
            if not sell_quote.ok:
                continue

            cost_usd = float(pos["cost_usd"])
            if cost_usd <= 0.0:
                continue
            profit_pct = (sell_quote.net_payout_usd - cost_usd) / cost_usd
            if (
                sell_quote.net_bid_per_share >= p_model_now + self.cfg.tp_model_edge_margin - 1e-9
                and profit_pct >= self.cfg.tp_min_profit_pct - 1e-9
            ):
                note = (
                    f"TRACKER_TP;bucket={b_label};side={side};net_bid={sell_quote.net_bid_per_share:.4f};"
                    f"p_model_now={p_model_now:.4f};profit_pct={profit_pct * 100:+.1f}%"
                )
                payout, pnl, cash_after = await self.db.close_position_take_profit(
                    position=pos,
                    sell_quote=sell_quote,
                    model_prob_now=p_model_now,
                    note=note,
                    closed_at_iso=tp_now_iso,
                )
                if slug:
                    self._last_tp_by_event[slug] = tp_now
                closed_count += 1
                logger.info(
                    "TRACKER_TP %s [%s %s]: net_bid=%.4f vs p_model=%.4f | payout=$%.2f pnl=$%+.2f (%.1f%%) cash=$%.2f",
                    slug,
                    b_label,
                    side,
                    sell_quote.net_bid_per_share,
                    p_model_now,
                    payout,
                    pnl,
                    profit_pct * 100.0,
                    cash_after,
                )
        return closed_count

    # ------------------------------------------------------------------
    # Main Scan Cycle
    # ------------------------------------------------------------------

    async def run_cycle(self) -> dict[str, Any]:
        now_utc = self._now_utc()
        summary: dict[str, Any] = {
            "ts": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "active_trackings": 0,
            "events_evaluated": 0,
            "events_stale": 0,
            "events_window_edge": 0,
            "entries_opened": 0,
            "recheck_closed": 0,
            "take_profits": 0,
            "resolved": 0,
            "http_429_count": self.client.http_429_count,
        }

        # 1. Always process resolutions (even if paused)
        summary["resolved"] = await self.process_resolutions()

        is_active, equity = await self._check_kill_switch_and_watermarks(now_utc)
        if not is_active:
            acct = await self.db.check_accounting()
            summary["equity_usd"] = round(equity, 2)
            summary["accounting_ok"] = bool(acct["accounting_ok"])
            await self.db.set_meta("last_scan_at", summary["ts"])
            await self.db.set_meta("accounting_ok", "1" if acct["accounting_ok"] else "0")
            await self.db.set_meta("last_scan_summary_json", json.dumps(summary))
            return summary

        # 2. Fetch active XTracker trackings
        try:
            trackings = await self.client.fetch_active_trackings()
            self._consecutive_api_errors = 0
        except Exception as exc:  # noqa: BLE001
            self._consecutive_api_errors += 1
            logger.error("XTracker /api/trackings failed (%d consecutive): %s", self._consecutive_api_errors, exc)
            await self._check_kill_switch_and_watermarks(now_utc)
            raise

        summary["active_trackings"] = len(trackings)
        live_forecasts: dict[str, WindowForecast] = {}
        all_books_cache: dict[str, dict[str, Any]] = {}
        candidate_signals: list[_CandidateSignal] = []

        for tr in trackings:
            tr_id = str(tr.get("id") or "").strip()
            event_slug = extract_slug_from_market_link(tr.get("marketLink"))
            if not tr_id or not event_slug:
                continue

            user = tr.get("user") if isinstance(tr.get("user"), dict) else {}
            handle = str(user.get("handle") or "").strip()
            platform = str(user.get("platform") or "X").strip()
            if not handle:
                continue

            w_start = parse_iso_utc(tr.get("startDate"))
            w_end = parse_iso_utc(tr.get("endDate"))
            if w_start is None or w_end is None or w_end <= w_start:
                continue

            # Ignore upcoming windows that have not started yet or windows already past endDate
            if now_utc < w_start:
                continue
            if now_utc >= w_end:
                continue

            # Fetch live tracking detail (`includeStats=true`)
            try:
                detail = await self.client.fetch_tracking_detail(tr_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("XTracker detail failed for %s: %s", event_slug, exc)
                summary["events_stale"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_STALE_TRACKER",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details=f"tracking_detail_error:{exc}",
                )
                continue

            if not isinstance(detail, dict) or not isinstance(detail.get("stats"), dict):
                summary["events_stale"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_STALE_TRACKER",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details="missing_stats_payload",
                )
                continue

            # Freshness check: user.lastSync must be <= 20 minutes old
            det_user = detail.get("user") if isinstance(detail.get("user"), dict) else user
            last_sync_raw = str(det_user.get("lastSync") or user.get("lastSync") or "").strip()
            last_sync_dt = parse_iso_utc(last_sync_raw)
            stale_minutes = (
                (now_utc - last_sync_dt).total_seconds() / 60.0 if last_sync_dt is not None else 9999.0
            )
            if last_sync_dt is None or stale_minutes > self.cfg.max_tracker_stale_minutes:
                summary["events_stale"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_STALE_TRACKER",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details=f"last_sync_age_min={stale_minutes:.1f}>max={self.cfg.max_tracker_stale_minutes}",
                )
                continue

            # Fetch exact Polymarket Gamma event & validate complete bucket partition + window alignment
            try:
                gamma_event = await self.client.fetch_gamma_event_by_slug(event_slug)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gamma event fetch failed for %s: %s", event_slug, exc)
                continue
            if gamma_event is None or bool(gamma_event.get("closed")):
                continue

            aligned_ok, align_reason = validate_window_alignment(
                tracker_end_utc=w_end,
                gamma_event=gamma_event,
            )
            if not aligned_ok:
                summary["events_stale"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_STALE_TRACKER",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details=f"window_alignment_failed:{align_reason}",
                )
                continue

            part = parse_and_validate_event_buckets(
                gamma_event,
                default_fee_rate=self.cfg.default_fee_rate,
                default_fee_exponent=self.cfg.default_fee_exponent,
            )
            if not part.valid:
                await self._log_skip_throttled(
                    reason="SKIP_INVALID_PARTITION",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details=part.reason,
                )
                continue

            stats = detail["stats"]
            try:
                current_count = int(stats.get("total"))
            except (TypeError, ValueError):
                summary["events_stale"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_STALE_TRACKER",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details="invalid_stats_total",
                )
                continue

            # Calibrate/load hourly profile & compute Negative Binomial forecast
            try:
                profile = await self._get_or_refresh_profile(handle, now_utc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Profile calibration failed for @%s: %s", handle, exc)
                summary["events_stale"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_STALE_TRACKER",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details=f"history_fetch_error:{exc}",
                )
                continue

            bounds_list = [CountBucketBounds(b.label, b.lower, b.upper) for b in part.buckets]
            fc = forecast_window(
                profile=profile,
                current_count=current_count,
                window_start_utc=w_start,
                window_end_utc=w_end,
                now_utc=now_utc,
                buckets=bounds_list,
            )
            live_forecasts[event_slug] = fc

            # Batch fetch CLOB books for BOTH YES and NO tokens of tradable buckets
            tradable_buckets = [b for b in part.buckets if b.tradable]
            token_ids: list[str] = []
            for b in tradable_buckets:
                token_ids.append(b.yes_token_id)
                token_ids.append(b.no_token_id)
            books = await self.client.fetch_clob_books_batch(token_ids) if token_ids else {}
            all_books_cache.update(books)

            # Check window timing guard (first 6h or last 120m) — blocks PROB entries while allowing
            # 100% deterministic dead buckets (N_now > U, DEAD_NO) inside the final 120m tail!
            in_window_start = fc.hours_elapsed < self.cfg.min_hours_elapsed
            in_window_tail = (fc.hours_remaining * 60.0) < self.cfg.min_minutes_remaining
            in_window_edge = in_window_start or in_window_tail
            if in_window_edge:
                summary["events_window_edge"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_WINDOW_EDGE",
                    event_slug=event_slug,
                    tracker_key=handle,
                    details=(
                        f"elapsed_h={fc.hours_elapsed:.2f}/min_{self.cfg.min_hours_elapsed:.1f}h,"
                        f"remaining_m={fc.hours_remaining * 60.0:.1f}/min_{self.cfg.min_minutes_remaining:.0f}m"
                    ),
                )

            # Evaluate BOTH YES and NO for every bucket to populate snapshot & find candidates
            min_edge_req = (
                self.cfg.prob_min_edge_long
                if fc.hours_remaining > self.cfg.long_horizon_hours
                else self.cfg.prob_min_edge_short
            )
            event_title = str(gamma_event.get("title") or tr.get("title") or event_slug)
            bucket_evals: list[dict[str, Any]] = []
            best_edge_val: float | None = None
            best_bucket_lbl: str | None = None
            best_side_lbl: str | None = None
            best_near_miss: tuple[float, ParsedBucketMarket, str, float, TrackerBuyQuote] | None = None
            event_has_candidate = False

            max_single_usd = round(equity * self.cfg.max_position_equity_pct, 2)

            for b in tradable_buckets:
                p_yes = fc.bucket_probs.get(b.label, 0.0)
                p_no = max(0.0, min(1.0, 1.0 - p_yes))
                is_dead = b.upper is not None and current_count > b.upper

                sides_to_check: list[tuple[str, str, float, bool]] = []
                if is_dead:
                    # Dead bucket: P(YES) == 0.0, P(NO) == 1.0 -> only NO is eligible (up to $0.992, net_roi >= 0.8%)
                    sides_to_check.append(("NO", b.no_token_id, 1.0, True))
                else:
                    sides_to_check.append(("YES", b.yes_token_id, p_yes, False))
                    sides_to_check.append(("NO", b.no_token_id, p_no, False))

                best_side_for_bucket: dict[str, Any] | None = None
                for side, tid, p_mod, dead_flag in sides_to_check:
                    book = books.get(tid)
                    min_px = 0.01 if dead_flag else self.cfg.prob_min_price
                    max_px = self.cfg.dead_no_max_price if dead_flag else self.cfg.prob_max_price

                    # Estimate target stake via fractional Kelly using best_ask preview, clamped [$15, 3% equity]
                    est_stake = self.cfg.min_position_usd
                    parsed_asks = parse_orderbook_side(book.get("asks"), side="asks") if isinstance(book, dict) else []
                    if parsed_asks:
                        first_ask = parsed_asks[0].price
                        if p_mod > first_ask:
                            k_stake = compute_kelly_stake_usd(
                                model_prob=p_mod,
                                effective_cost_per_share=first_ask,
                                equity_usd=equity,
                                kelly_fraction=self.cfg.kelly_fraction,
                                min_position_usd=self.cfg.min_position_usd,
                                max_position_equity_pct=self.cfg.max_position_equity_pct,
                            )
                            if k_stake >= self.cfg.min_position_usd:
                                est_stake = k_stake

                    quote = simulate_buy_tracker(
                        book,
                        model_prob=p_mod,
                        target_budget_usd=min(est_stake, max_single_usd),
                        min_position_usd=self.cfg.min_position_usd,
                        min_price=min_px,
                        max_price=max_px,
                        min_edge=min_edge_req,
                        is_dead_deterministic_no=dead_flag,
                        dead_no_min_net_roi=self.cfg.dead_no_min_net_roi,
                        depth_buffer_multiplier=self.cfg.depth_buffer_multiplier,
                        fee_rate=b.fee_rate,
                        fee_exponent=b.fee_exponent,
                    )

                    # Track observed edge for snapshot even if rejected
                    obs_edge = quote.net_edge if quote.effective_cost_per_share > 0 else (
                        (p_mod - quote.best_ask) if quote.best_ask > 0 else -1.0
                    )
                    if best_edge_val is None or obs_edge > best_edge_val:
                        best_edge_val = round(obs_edge, 4)
                        best_bucket_lbl = b.label
                        best_side_lbl = side

                    if best_side_for_bucket is None or obs_edge > best_side_for_bucket["net_edge"]:
                        best_side_for_bucket = {
                            "label": b.label,
                            "side": side,
                            "p_model": round(p_mod, 4),
                            "best_ask": round(quote.best_ask, 4),
                            "vwap": round(quote.entry_vwap or quote.best_ask, 4),
                            "net_edge": round(obs_edge, 4),
                            "dead": is_dead,
                            "ok": quote.ok,
                            "reject": quote.reject_reason,
                        }

                    # Probabilistic bets are strictly blocked during window edge (first 6h or last 120m);
                    # 100% deterministic DEAD_NO buckets (N_now > U) remain eligible inside the final 120m tail!
                    blocked_by_window_edge = in_window_edge if not dead_flag else in_window_start
                    if quote.ok and not blocked_by_window_edge:
                        event_has_candidate = True
                        candidate_signals.append(
                            _CandidateSignal(
                                event_slug=event_slug,
                                event_title=event_title,
                                tracker_key=handle,
                                bucket=b,
                                side=side,
                                token_id=tid,
                                entry_kind="DEAD_NO" if dead_flag else "PROB",
                                model_prob=p_mod,
                                min_edge=min_edge_req,
                                min_price=min_px,
                                max_price=max_px,
                                is_dead_no=dead_flag,
                                initial_quote=quote,
                                current_count=current_count,
                                hours_remaining=fc.hours_remaining,
                            )
                        )
                    elif not quote.ok and not blocked_by_window_edge and quote.reject_reason in ("SKIP_EDGE", "SKIP_LIQUIDITY"):
                        if best_near_miss is None or obs_edge > best_near_miss[0]:
                            best_near_miss = (obs_edge, b, side, p_mod, quote)

                if best_side_for_bucket is not None:
                    bucket_evals.append(best_side_for_bucket)

            # Sort bucket_evals by net_edge desc and persist top 12 for compact UI snapshot
            bucket_evals.sort(key=lambda x: x["net_edge"], reverse=True)
            await self.db.record_tracker_snapshot(
                event_slug=event_slug,
                event_title=event_title,
                tracker_key=handle,
                platform=platform,
                window_start=w_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                window_end=w_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                current_count=current_count,
                hours_elapsed=fc.hours_elapsed,
                hours_remaining=fc.hours_remaining,
                proj_mean=fc.proj_mean,
                proj_std=fc.proj_std,
                dispersion_k=fc.dispersion_k,
                pace_multiplier=fc.pace_multiplier,
                best_edge=best_edge_val,
                best_bucket_label=best_bucket_lbl,
                best_side=best_side_lbl,
                last_synced_at=last_sync_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                bucket_evals=bucket_evals[:12],
                synced_at=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            summary["events_evaluated"] += 1

            # Record single best near-miss skip for funnel visibility if event had no qualifying entry
            if not event_has_candidate and not in_window_edge and best_near_miss is not None:
                obs_e, mb, mside, mp, mq = best_near_miss
                await self._log_skip_throttled(
                    reason=mq.reject_reason or "SKIP_EDGE",
                    event_slug=event_slug,
                    tracker_key=handle,
                    condition_id=mb.condition_id,
                    bucket_label=mb.label,
                    question=mb.question,
                    side=mside,
                    price=mq.entry_vwap or mq.best_ask,
                    model_prob=mp,
                    net_edge=obs_e,
                    details=f"proj={fc.proj_mean:.1f}+-{fc.proj_std:.1f};n_now={current_count};req_edge={min_edge_req:.2f}",
                )

        # 3. Check model-driven early Take-Profit (`TRACKER_TP`) on open positions
        summary["take_profits"] = await self.process_take_profits(live_forecasts, all_books_cache, now_utc=now_utc)

        # 4. Execute top candidate entries (highest net_edge first) with strict caps, post-TP cooldown & RECHECK_3S
        candidate_signals.sort(key=lambda s: s.initial_quote.net_edge, reverse=True)
        for sig in candidate_signals:
            if summary["entries_opened"] >= self.cfg.max_new_entries_per_cycle:
                break

            if await self.db.has_open_condition(sig.bucket.condition_id):
                continue

            # Post-TRACKER_TP cooldown on re-entering the same event_slug (prevents 3s flip-flops!)
            if self.cfg.tp_event_cooldown_minutes > 0.0:
                last_tp_dt = self._last_tp_by_event.get(sig.event_slug)
                if last_tp_dt is None:
                    db_tp_ts = await self.db.get_last_tp_timestamp(sig.event_slug)
                    if db_tp_ts:
                        last_tp_dt = parse_iso_utc(db_tp_ts)
                        if last_tp_dt is not None:
                            self._last_tp_by_event[sig.event_slug] = last_tp_dt
                if last_tp_dt is not None:
                    elapsed_tp_min = (now_utc - last_tp_dt).total_seconds() / 60.0
                    if 0.0 <= elapsed_tp_min < self.cfg.tp_event_cooldown_minutes:
                        await self._log_skip_throttled(
                            reason="SKIP_EVENT_COOLDOWN",
                            event_slug=sig.event_slug,
                            tracker_key=sig.tracker_key,
                            condition_id=sig.bucket.condition_id,
                            bucket_label=sig.bucket.label,
                            question=sig.bucket.question,
                            side=sig.side,
                            price=sig.initial_quote.entry_vwap,
                            model_prob=sig.model_prob,
                            net_edge=sig.initial_quote.net_edge,
                            details=f"post_tp_cooldown={elapsed_tp_min:.1f}m/{self.cfg.tp_event_cooldown_minutes:.0f}m",
                        )
                        continue

            state = await self.db.get_bot_state()
            cash = float(state.get("cash_usd", 0.0))
            total_open_cost, cost_by_event, cnt_by_event = await self.db.get_open_exposure_stats()
            prob_cost_by_event, prob_cnt_by_event = await self.db.get_open_prob_exposure_stats()
            cur_equity = round(cash + total_open_cost, 4)

            max_total_exp = cur_equity * self.cfg.max_total_exposure_pct
            min_cash_res = cur_equity * self.cfg.min_cash_reserve_pct
            max_event_exp = cur_equity * self.cfg.max_event_exposure_pct
            max_single = cur_equity * self.cfg.max_position_equity_pct
            max_prob_positions = min(self.cfg.max_open_positions_per_event, self.cfg.max_open_buckets_per_event)

            if not sig.is_dead_no:
                # Strict anti-correlation event cap for probabilistic bets: max 1 open PROB position & 3.0% equity
                ev_prob_cnt = prob_cnt_by_event.get(sig.event_slug, 0)
                ev_prob_cost = prob_cost_by_event.get(sig.event_slug, 0.0)
                rem_event_budget = max_event_exp - ev_prob_cost
                if ev_prob_cnt >= max_prob_positions or rem_event_budget < self.cfg.min_position_usd - 1e-6:
                    await self._log_skip_throttled(
                        reason="SKIP_EVENT_CAP",
                        event_slug=sig.event_slug,
                        tracker_key=sig.tracker_key,
                        condition_id=sig.bucket.condition_id,
                        bucket_label=sig.bucket.label,
                        question=sig.bucket.question,
                        side=sig.side,
                        price=sig.initial_quote.entry_vwap,
                        model_prob=sig.model_prob,
                        net_edge=sig.initial_quote.net_edge,
                        details=f"prob_event_open={ev_prob_cnt}/{max_prob_positions};prob_cost=${ev_prob_cost:.2f}/${max_event_exp:.2f}",
                    )
                    continue
            else:
                # Deterministic dead buckets (N_now > U) do not share directional risk with PROB threshold bets,
                # capped safely at max(event_cap, 2x single position = 6%) per event.
                ev_cnt = cnt_by_event.get(sig.event_slug, 0)
                ev_cost = cost_by_event.get(sig.event_slug, 0.0)
                dead_event_cap = max(max_event_exp, cur_equity * self.cfg.max_position_equity_pct * 2.0)
                rem_event_budget = dead_event_cap - ev_cost
                if ev_cnt >= max(2, max_prob_positions + 1) or rem_event_budget < self.cfg.min_position_usd - 1e-6:
                    await self._log_skip_throttled(
                        reason="SKIP_EVENT_CAP",
                        event_slug=sig.event_slug,
                        tracker_key=sig.tracker_key,
                        condition_id=sig.bucket.condition_id,
                        bucket_label=sig.bucket.label,
                        question=sig.bucket.question,
                        side=sig.side,
                        price=sig.initial_quote.entry_vwap,
                        model_prob=sig.model_prob,
                        net_edge=sig.initial_quote.net_edge,
                        details=f"dead_event_open={ev_cnt};cost=${ev_cost:.2f}/${dead_event_cap:.2f}",
                    )
                    continue

            rem_total_budget = min(max_total_exp - total_open_cost, cash - min_cash_res)
            if rem_total_budget < self.cfg.min_position_usd - 1e-6:
                await self._log_skip_throttled(
                    reason="SKIP_EXPOSURE_CAP",
                    event_slug=sig.event_slug,
                    tracker_key=sig.tracker_key,
                    condition_id=sig.bucket.condition_id,
                    bucket_label=sig.bucket.label,
                    question=sig.bucket.question,
                    side=sig.side,
                    price=sig.initial_quote.entry_vwap,
                    model_prob=sig.model_prob,
                    net_edge=sig.initial_quote.net_edge,
                    details=f"total_open=${total_open_cost:.2f}/${max_total_exp:.2f};cash=${cash:.2f}",
                )
                continue

            hard_cap = min(max_single, rem_event_budget, rem_total_budget)
            target_stake = compute_kelly_stake_usd(
                model_prob=sig.model_prob,
                effective_cost_per_share=sig.initial_quote.effective_cost_per_share,
                equity_usd=cur_equity,
                kelly_fraction=self.cfg.kelly_fraction,
                min_position_usd=self.cfg.min_position_usd,
                max_position_equity_pct=self.cfg.max_position_equity_pct,
                hard_cap_usd=hard_cap,
            )
            if target_stake < self.cfg.min_position_usd - 1e-6:
                continue

            # Mandatory anti-HFT RECHECK_3S
            if self.cfg.recheck_delay_seconds > 0.0:
                await self._sleep(self.cfg.recheck_delay_seconds)

            recheck_book = await self.client.fetch_clob_book(sig.token_id)
            final_quote = simulate_buy_tracker(
                recheck_book,
                model_prob=sig.model_prob,
                target_budget_usd=target_stake,
                min_position_usd=self.cfg.min_position_usd,
                min_price=sig.min_price,
                max_price=sig.max_price,
                min_edge=sig.min_edge,
                is_dead_deterministic_no=sig.is_dead_no,
                dead_no_min_net_roi=self.cfg.dead_no_min_net_roi,
                depth_buffer_multiplier=self.cfg.depth_buffer_multiplier,
                fee_rate=sig.bucket.fee_rate,
                fee_exponent=sig.bucket.fee_exponent,
            )
            if not final_quote.ok:
                summary["recheck_closed"] += 1
                await self._log_skip_throttled(
                    reason="SKIP_WINDOW_CLOSED",
                    event_slug=sig.event_slug,
                    tracker_key=sig.tracker_key,
                    condition_id=sig.bucket.condition_id,
                    bucket_label=sig.bucket.label,
                    question=sig.bucket.question,
                    side=sig.side,
                    price=final_quote.entry_vwap or final_quote.best_ask,
                    model_prob=sig.model_prob,
                    net_edge=final_quote.net_edge,
                    details=f"recheck_3s_failed:{final_quote.reject_reason}",
                    bypass_throttle=True,
                )
                continue

            pos_id, cash_after = await self.db.open_tracker_position(
                condition_id=sig.bucket.condition_id,
                token_id=sig.token_id,
                event_slug=sig.event_slug,
                event_title=sig.event_title,
                tracker_key=sig.tracker_key,
                bucket_label=sig.bucket.label,
                bucket_lower=sig.bucket.lower,
                bucket_upper=sig.bucket.upper,
                question=sig.bucket.question,
                side=sig.side,
                entry_kind=sig.entry_kind,
                quote=final_quote,
                fee_rate=sig.bucket.fee_rate,
                fee_exponent=sig.bucket.fee_exponent,
                model_prob=sig.model_prob,
                count_at_entry=sig.current_count,
                end_date=sig.bucket.end_date,
            )
            summary["entries_opened"] += 1
            logger.info(
                "OPEN #%d %s [%s %s %s]: vwap=%.4f eff=%.4f p_model=%.3f edge=%+.3f cost=$%.2f fee=$%.3f cash=$%.2f",
                pos_id,
                sig.event_slug,
                sig.bucket.label,
                sig.side,
                sig.entry_kind,
                final_quote.entry_vwap,
                final_quote.effective_cost_per_share,
                sig.model_prob,
                final_quote.net_edge,
                final_quote.total_cost_usd,
                final_quote.fee_usd,
                cash_after,
            )

        # 5. Double-entry accounting audit & bot_meta telemetry
        acct = await self.db.check_accounting()
        summary["accounting_ok"] = acct["accounting_ok"]
        summary["equity_usd"] = acct["equity_usd"]
        summary["cash_usd"] = acct["cash_usd"]
        summary["open_cost_usd"] = acct["open_cost_usd"]
        summary["http_429_count"] = self.client.http_429_count

        await self.db.set_meta("last_scan_at", utc_now_iso())
        await self.db.set_meta("accounting_ok", "1" if acct["accounting_ok"] else "0")
        await self.db.set_meta("accounting_drift_usd", f"{acct['drift_usd']:.4f}")
        await self.db.set_meta("http_429_count", str(self.client.http_429_count))
        await self.db.set_meta("tracked_events_count", str(summary["events_evaluated"]))
        await self.db.set_meta("last_scan_summary_json", json.dumps(summary, ensure_ascii=False))
        return summary
