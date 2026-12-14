"""sim_poly_sport — Paper-trading Sports Value bot (Sharp Bookmakers vs Polymarket CLOB).

Strictly Paper Mode ($2,000 virtual bankroll). Zero real orders are ever submitted.
Includes bidirectional cross-bot opposite-side protection with sim_poly_copy (SKIP_CROSS_BOT_OPPOSITE).
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from src.config import BotConfig, load_config, mask_proxy_url
from src.cross_bot_guard import check_sibling_opposite_position
from src.db import SportDB, utc_now_iso
from src.devig import devig_power
from src.matcher import (
    ParsedPolyMatch,
    check_match_timing,
    match_poly_event_to_sharp,
    parse_polymarket_sports_event,
)
from src.odds_client import OddsFetchReport, SharpOddsClient
from src.orderbook import simulate_buy_from_orderbook
from src.polymarket_api import PolymarketClient
from src.sizing import compute_kelly_stake
from src.telegram_bot import TelegramNotifier

logger = logging.getLogger("poly_sport")


class SportValueBot:
    def __init__(self, cfg: BotConfig) -> None:
        self.cfg = cfg
        self.db = SportDB(cfg.db_path, bot_id=cfg.bot_id)
        self.odds_client = SharpOddsClient(
            provider=cfg.odds_provider,
            odds_api_key=cfg.odds_api_key,
            the_odds_api_bookmakers=cfg.the_odds_api_bookmakers,
            cache_ttl_seconds=cfg.odds_cache_ttl_seconds,
            timeout_seconds=cfg.http_timeout_seconds,
            proxy_url=cfg.proxy_url,
        )
        self.poly_client = PolymarketClient(
            timeout_seconds=cfg.http_timeout_seconds,
            proxy_url=cfg.proxy_url,
        )
        self.tg = TelegramNotifier(cfg.telegram)
        self._stop_event = asyncio.Event()
        self._trade_lock = asyncio.Lock()
        self._skip_cooldowns: dict[tuple[str, str], float] = {}
        self._consecutive_api_errors = 0

    async def start(self) -> None:
        await self.db.connect(initial_balance_usd=self.cfg.initial_balance_usd)
        logger.info(
            "sim_poly_sport started in PAPER MODE (provider=%s, proxy=%s, sports=%s, sibling_copy_db=%s)",
            self.cfg.odds_provider,
            mask_proxy_url(self.cfg.proxy_url) or "direct",
            ",".join(self.cfg.sports),
            self.cfg.sibling_copy_db_path,
        )
        tasks = [
            asyncio.create_task(self._scan_loop(), name="scan_loop"),
            asyncio.create_task(self._resolve_loop(), name="resolve_loop"),
            asyncio.create_task(self._kill_switch_loop(), name="kill_switch_loop"),
        ]
        try:
            await self._stop_event.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.odds_client.aclose()
            await self.poly_client.aclose()
            await self.tg.aclose()
            await self.db.close()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def _sleep_cancelable(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _should_log_skip(self, key: tuple[str, str], logged_count: int) -> bool:
        if logged_count >= self.cfg.max_skip_logs_per_cycle:
            return False
        now = time.monotonic()
        last = self._skip_cooldowns.get(key)
        if last is not None and (now - last) < self.cfg.skip_log_cooldown_seconds:
            return False
        self._skip_cooldowns[key] = now
        return True

    async def _scan_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_scan_cycle()
            except Exception as exc:
                self._consecutive_api_errors += 1
                logger.exception("Scan cycle error (#%d): %s", self._consecutive_api_errors, exc)
            await self._sleep_cancelable(self.cfg.scan_interval_seconds)

    async def _resolve_loop(self) -> None:
        await self._sleep_cancelable(15)
        while not self._stop_event.is_set():
            try:
                await self.run_resolve_cycle()
            except Exception as exc:
                logger.exception("Resolve cycle error: %s", exc)
            await self._sleep_cancelable(self.cfg.resolve_interval_seconds)

    async def _kill_switch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.check_kill_switch()
            except Exception as exc:
                logger.warning("Kill-switch check error: %s", exc)
            await self._sleep_cancelable(self.cfg.kill_switch_interval_seconds)

    async def check_kill_switch(self) -> None:
        st = await self.db.get_state()
        open_cost = await self.db.get_open_cost_usd()
        realized_eq = st.cash_usd + open_cost
        tz = ZoneInfo(self.cfg.timezone)
        today_key = datetime.now(tz).strftime("%Y-%m-%d")
        await self.db.update_watermarks(realized_eq, today_key)
        st = await self.db.get_state()

        if not st.is_active:
            return

        daily_pnl = await self.db.get_daily_realized_pnl_usd(datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        daily_loss_pct = (-daily_pnl / st.daily_start_equity_usd) if (daily_pnl < 0 and st.daily_start_equity_usd > 0) else 0.0
        dd_pct = ((st.peak_equity_usd - realized_eq) / st.peak_equity_usd) if st.peak_equity_usd > 0 else 0.0

        if daily_loss_pct >= self.cfg.kill_switch.max_daily_loss_pct:
            reason = f"kill_switch_daily_loss (-{daily_loss_pct * 100:.1f}% >= {self.cfg.kill_switch.max_daily_loss_pct * 100:.1f}%)"
            await self.db.set_active(False, reason)
            logger.error("KILL SWITCH TRIGGERED: %s", reason)
            if self.cfg.telegram.notify_kill_switch:
                await self.tg.send(f"🛑 <b>sim_poly_sport</b>: {reason}")
        elif dd_pct >= self.cfg.kill_switch.max_drawdown_pct:
            reason = f"kill_switch_max_drawdown (-{dd_pct * 100:.1f}% >= {self.cfg.kill_switch.max_drawdown_pct * 100:.1f}%)"
            await self.db.set_active(False, reason)
            logger.error("KILL SWITCH TRIGGERED: %s", reason)
            if self.cfg.telegram.notify_kill_switch:
                await self.tg.send(f"🛑 <b>sim_poly_sport</b>: {reason}")

    async def run_resolve_cycle(self) -> int:
        open_pos = await self.db.get_open_positions()
        resolved_count = 0
        for pos in open_pos:
            res = await self.poly_client.check_resolution(pos.condition_id, pos.token_id)
            if res.resolved and res.payout_per_share is not None:
                async with self._trade_lock:
                    payout, pnl = await self.db.resolve_position(pos, res.payout_per_share, source=res.source)
                resolved_count += 1
                logger.info(
                    "RESOLVE [%s] %s (%s) -> %s payout=$%.2f pnl=%+.2f",
                    pos.sport.upper(), pos.match_title, pos.outcome, res.note, payout, pnl,
                )
                if self.cfg.telegram.notify_resolves:
                    await self.tg.send(
                        f"🏁 <b>Спорт-Value RESOLVE</b>: {pos.match_title} ({pos.outcome}) → "
                        f"<b>{res.note}</b> | PnL: <b>{pnl:+.2f}$</b>"
                    )
        return resolved_count

    async def run_scan_cycle(self) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        st = await self.db.get_state()

        # 1. Discover live Polymarket sports events first (even when odds provider is awaiting key)
        raw_poly_events = await self.poly_client.fetch_upcoming_sports_events(
            sports=self.cfg.sports,
            max_hours_ahead=max(self.cfg.max_hours_to_start + 24.0, 96.0),
        )

        parsed_matches: list[ParsedPolyMatch] = []
        skip_counts: dict[str, int] = {}
        skip_logs_written = 0

        for sport_hint, ev in raw_poly_events:
            pm = parse_polymarket_sports_event(ev, sport_hint=sport_hint)
            if not pm.ok:
                skip_counts[pm.reason] = skip_counts.get(pm.reason, 0) + 1
                continue
            ok_time, time_reason = check_match_timing(
                pm.start_time_utc,
                now_utc,
                min_minutes_to_start=self.cfg.min_minutes_to_start,
                max_hours_to_start=self.cfg.max_hours_to_start,
            )
            if not ok_time:
                skip_counts[time_reason] = skip_counts.get(time_reason, 0) + 1
                if self._should_log_skip((pm.event_id, time_reason), skip_logs_written):
                    await self.db.log_skip(
                        action=time_reason,
                        condition_id=pm.legs[0].condition_id if pm.legs else "",
                        question=pm.title,
                        sport=pm.sport,
                        match_title=pm.title,
                        start_time_utc=pm.start_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if pm.start_time_utc else "",
                        note=f"pre_match_window ({self.cfg.min_minutes_to_start}m..{self.cfg.max_hours_to_start:g}h)",
                    )
                    skip_logs_written += 1
                continue
            parsed_matches.append(pm)

        # 2. Fetch live sharp bookmaker odds (ZERO fake/mock odds ever!)
        odds_report: OddsFetchReport = await self.odds_client.fetch_sharp_events(self.cfg.sports)
        self._consecutive_api_errors = 0

        poly_by_sport: dict[str, int] = {}
        for pm in parsed_matches:
            poly_by_sport[pm.sport] = poly_by_sport.get(pm.sport, 0) + 1

        if not odds_report.ok:
            summary = {
                "scanned_at": utc_now_iso(),
                "mode": "standby_awaiting_sharp_odds",
                "provider_configured": self.cfg.odds_provider,
                "provider_used": odds_report.provider_used,
                "provider_status": odds_report.status,
                "provider_error": odds_report.error_detail,
                "odds_api_key_configured": bool(self.cfg.odds_api_key),
                "requests_remaining": odds_report.requests_remaining,
                "poly_events_raw": len(raw_poly_events),
                "poly_matches_parsed": len(parsed_matches),
                "poly_by_sport": poly_by_sport,
                "sharp_events_count": 0,
                "matched_events_count": 0,
                "trades_opened": 0,
                "skip_counts": skip_counts,
            }
            await self.db.save_scan_summary(summary)
            logger.warning(
                "SCAN STANDBY: sharp odds unavailable (provider=%s, status=%s, detail=%s) | "
                "Polymarket discovered raw=%d, parsed_prematch=%d (%s) — 0 fake odds used, 0 trades opened.",
                odds_report.provider_used,
                odds_report.status,
                odds_report.error_detail,
                len(raw_poly_events),
                len(parsed_matches),
                poly_by_sport,
            )
            return summary

        if not st.is_active:
            summary = {
                "scanned_at": utc_now_iso(),
                "mode": "paused",
                "provider_configured": self.cfg.odds_provider,
                "provider_used": odds_report.provider_used,
                "provider_status": odds_report.status,
                "odds_api_key_configured": bool(self.cfg.odds_api_key),
                "requests_remaining": odds_report.requests_remaining,
                "poly_events_raw": len(raw_poly_events),
                "poly_matches_parsed": len(parsed_matches),
                "poly_by_sport": poly_by_sport,
                "sharp_events_count": len(odds_report.events),
                "matched_events_count": 0,
                "trades_opened": 0,
                "skip_counts": skip_counts,
            }
            await self.db.save_scan_summary(summary)
            return summary

        # 3. Match parsed Polymarket games against sharp events, devig, inspect CLOB, and simulate Paper buys
        matched_count = 0
        trades_opened = 0

        for pm in parsed_matches:
            if trades_opened >= self.cfg.max_new_trades_per_cycle:
                break

            mapping = match_poly_event_to_sharp(
                pm,
                odds_report.events,
                time_tolerance_hours=self.cfg.match_time_tolerance_hours,
            )
            if not mapping.ok or mapping.sharp_event is None:
                skip_counts[mapping.reason] = skip_counts.get(mapping.reason, 0) + 1
                if mapping.reason == "SKIP_MATCH_AMBIGUOUS" and self._should_log_skip((pm.event_id, mapping.reason), skip_logs_written):
                    await self.db.log_skip(
                        action="SKIP_MATCH_AMBIGUOUS",
                        condition_id=pm.legs[0].condition_id if pm.legs else "",
                        question=pm.title,
                        sport=pm.sport,
                        match_title=pm.title,
                        note="ambiguous_sharp_match",
                    )
                    skip_logs_written += 1
                continue

            matched_count += 1
            se = mapping.sharp_event
            raw_odds = (
                (se.odds_home, se.odds_draw, se.odds_away)
                if (se.is_three_way and se.odds_draw is not None)
                else (se.odds_home, se.odds_away)
            )
            devig = devig_power(raw_odds, max_overround=self.cfg.max_overround)
            if not devig.ok:
                skip_counts[devig.reason] = skip_counts.get(devig.reason, 0) + 1
                if self._should_log_skip((pm.event_id, devig.reason), skip_logs_written):
                    await self.db.log_skip(
                        action=devig.reason,
                        condition_id=pm.legs[0].condition_id if pm.legs else "",
                        question=pm.title,
                        sport=se.sport,
                        league=se.league,
                        match_title=pm.title,
                        start_time_utc=se.start_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        sharp_book=se.bookmaker,
                        overround=round(devig.overround, 4),
                        note=f"overround={devig.overround:.4f} > {self.cfg.max_overround:.2f}",
                    )
                    skip_logs_written += 1
                continue

            # Evaluate every leg of the match and pick best clean value edge
            best_candidate: dict[str, Any] | None = None
            for leg in pm.legs:
                if await self.db.has_open_condition(leg.condition_id):
                    continue
                sharp_idx = mapping.leg_to_sharp_index[leg.token_id]
                fair_p = devig.fair_probs[sharp_idx]
                sharp_odd = float(raw_odds[sharp_idx])

                book = await self.poly_client.fetch_orderbook(leg.token_id)
                probe_sim = simulate_buy_from_orderbook(
                    book,
                    notional_usd=self.cfg.max_trade_usd,
                    taker_fee_rate=self.cfg.taker_fee_rate,
                    max_spread=self.cfg.max_spread,
                    max_ask_slippage_abs=self.cfg.max_ask_slippage_abs,
                    min_book_liquidity_usd=self.cfg.min_book_liquidity_usd,
                    min_entry_price=self.cfg.min_entry_price,
                    max_entry_price=self.cfg.max_entry_price,
                )
                if not probe_sim.ok:
                    skip_counts[probe_sim.reason] = skip_counts.get(probe_sim.reason, 0) + 1
                    continue

                net_edge = fair_p - probe_sim.effective_price
                if net_edge < self.cfg.min_edge:
                    skip_counts["SKIP_EDGE"] = skip_counts.get("SKIP_EDGE", 0) + 1
                    if net_edge >= 0.0 and self._should_log_skip((leg.token_id, "SKIP_EDGE"), skip_logs_written):
                        await self.db.log_skip(
                            action="SKIP_EDGE",
                            condition_id=leg.condition_id,
                            question=leg.question,
                            sport=se.sport,
                            league=se.league,
                            match_title=pm.title,
                            start_time_utc=se.start_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            outcome=leg.outcome_label,
                            token_id=leg.token_id,
                            sharp_book=se.bookmaker,
                            sharp_decimal_odds=sharp_odd,
                            overround=round(devig.overround, 4),
                            fair_prob=round(fair_p, 4),
                            market_vwap=round(probe_sim.vwap_price, 4),
                            net_edge=round(net_edge, 4),
                            note=f"edge={net_edge * 100:+.2f}% < {self.cfg.min_edge * 100:.1f}%",
                        )
                        skip_logs_written += 1
                    continue
                if net_edge > self.cfg.max_suspect_edge:
                    skip_counts["SKIP_SUSPECT_EDGE"] = skip_counts.get("SKIP_SUSPECT_EDGE", 0) + 1
                    if self._should_log_skip((leg.token_id, "SKIP_SUSPECT_EDGE"), skip_logs_written):
                        await self.db.log_skip(
                            action="SKIP_SUSPECT_EDGE",
                            condition_id=leg.condition_id,
                            question=leg.question,
                            sport=se.sport,
                            league=se.league,
                            match_title=pm.title,
                            start_time_utc=se.start_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            outcome=leg.outcome_label,
                            token_id=leg.token_id,
                            sharp_book=se.bookmaker,
                            sharp_decimal_odds=sharp_odd,
                            overround=round(devig.overround, 4),
                            fair_prob=round(fair_p, 4),
                            market_vwap=round(probe_sim.vwap_price, 4),
                            net_edge=round(net_edge, 4),
                            note=f"suspect_edge={net_edge * 100:.1f}% > {self.cfg.max_suspect_edge * 100:.1f}%",
                        )
                        skip_logs_written += 1
                    continue

                if best_candidate is None or net_edge > best_candidate["net_edge"]:
                    best_candidate = {
                        "leg": leg,
                        "fair_p": fair_p,
                        "sharp_odd": sharp_odd,
                        "book": book,
                        "net_edge": net_edge,
                        "probe_sim": probe_sim,
                    }

            if best_candidate is None:
                continue

            leg = best_candidate["leg"]
            # Bidirectional cross-bot opposite-side protection against sim_poly_copy
            cross_check = check_sibling_opposite_position(
                sibling_db_path=self.cfg.sibling_copy_db_path,
                sibling_bot_name="poly_copy",
                condition_id=leg.condition_id,
                incoming_token_id=leg.token_id,
            )
            if cross_check.blocked:
                skip_counts["SKIP_CROSS_BOT_OPPOSITE"] = skip_counts.get("SKIP_CROSS_BOT_OPPOSITE", 0) + 1
                await self.db.log_skip(
                    action="SKIP_CROSS_BOT_OPPOSITE",
                    condition_id=leg.condition_id,
                    question=leg.question,
                    sport=se.sport,
                    league=se.league,
                    match_title=pm.title,
                    start_time_utc=se.start_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    outcome=leg.outcome_label,
                    token_id=leg.token_id,
                    sharp_book=se.bookmaker,
                    sharp_decimal_odds=best_candidate["sharp_odd"],
                    overround=round(devig.overround, 4),
                    fair_prob=round(best_candidate["fair_p"], 4),
                    market_vwap=round(best_candidate["probe_sim"].vwap_price, 4),
                    net_edge=round(best_candidate["net_edge"], 4),
                    note=cross_check.note,
                )
                logger.info(
                    "SKIP_CROSS_BOT_OPPOSITE [%s] %s (%s) — %s",
                    se.sport.upper(), pm.title, leg.outcome_label, cross_check.note,
                )
                continue

            async with self._trade_lock:
                st = await self.db.get_state()
                if not st.is_active or await self.db.has_open_condition(leg.condition_id):
                    continue
                open_cost = await self.db.get_open_cost_usd()
                equity = st.cash_usd + open_cost
                sizing = compute_kelly_stake(
                    fair_prob=best_candidate["fair_p"],
                    effective_price=best_candidate["probe_sim"].effective_price,
                    cash_usd=st.cash_usd,
                    current_open_cost_usd=open_cost,
                    equity_usd=equity,
                    kelly_fraction=self.cfg.kelly_fraction,
                    min_trade_usd=self.cfg.min_trade_usd,
                    max_trade_usd=self.cfg.max_trade_usd,
                    max_total_exposure_pct=self.cfg.max_total_exposure_pct,
                )
                if not sizing.ok:
                    skip_counts[sizing.reason] = skip_counts.get(sizing.reason, 0) + 1
                    continue

                final_sim = simulate_buy_from_orderbook(
                    best_candidate["book"],
                    notional_usd=sizing.stake_usd,
                    taker_fee_rate=self.cfg.taker_fee_rate,
                    max_spread=self.cfg.max_spread,
                    max_ask_slippage_abs=self.cfg.max_ask_slippage_abs,
                    min_book_liquidity_usd=self.cfg.min_book_liquidity_usd,
                    min_entry_price=self.cfg.min_entry_price,
                    max_entry_price=self.cfg.max_entry_price,
                )
                if not final_sim.ok:
                    skip_counts[final_sim.reason] = skip_counts.get(final_sim.reason, 0) + 1
                    continue

                final_edge = best_candidate["fair_p"] - final_sim.effective_price
                if final_edge < self.cfg.min_edge:
                    skip_counts["SKIP_EDGE"] = skip_counts.get("SKIP_EDGE", 0) + 1
                    continue

                await self.db.open_position(
                    condition_id=leg.condition_id,
                    event_slug=leg.event_slug,
                    question=leg.question,
                    sport=se.sport,
                    league=se.league,
                    match_title=pm.title,
                    home_team=se.home_team,
                    away_team=se.away_team,
                    start_time_utc=se.start_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    outcome=leg.outcome_label,
                    token_id=leg.token_id,
                    odds_provider=odds_report.provider_used,
                    sharp_book=se.bookmaker,
                    sharp_decimal_odds=best_candidate["sharp_odd"],
                    overround=round(devig.overround, 4),
                    fair_prob=round(best_candidate["fair_p"], 4),
                    entry_vwap=round(final_sim.vwap_price, 4),
                    effective_price=round(final_sim.effective_price, 4),
                    edge_at_entry=round(final_edge, 4),
                    shares=final_sim.shares,
                    cost_usd=sizing.stake_usd,
                    fee_usd=final_sim.fee_usd,
                    note=f"book={se.bookmaker};odds={best_candidate['sharp_odd']:.3f};fair={best_candidate['fair_p']*100:.1f}%;edge={final_edge*100:+.1f}%",
                )
                trades_opened += 1
                logger.info(
                    "BUY [%s] %s (%s) $%.2f @ %.4f (fair=%.1f%%, edge=%+.1f%%, %s=%.2f)",
                    se.sport.upper(), pm.title, leg.outcome_label, sizing.stake_usd,
                    final_sim.effective_price, best_candidate["fair_p"] * 100.0,
                    final_edge * 100.0, se.bookmaker, best_candidate["sharp_odd"],
                )
                if self.cfg.telegram.notify_buys:
                    await self.tg.send(
                        f"🎯 <b>Спорт-Value BUY</b> ({se.sport.upper()})\n"
                        f"{pm.title} → <b>{leg.outcome_label}</b>\n"
                        f"Ставка: <b>${sizing.stake_usd:.2f}</b> @ {final_sim.effective_price:.3f} | "
                        f"Fair: <b>{best_candidate['fair_p']*100:.1f}%</b> | Edge: <b>{final_edge*100:+.1f}%</b>"
                    )

        summary = {
            "scanned_at": utc_now_iso(),
            "mode": "active",
            "provider_configured": self.cfg.odds_provider,
            "provider_used": odds_report.provider_used,
            "provider_status": odds_report.status,
            "provider_error": odds_report.error_detail,
            "odds_api_key_configured": bool(self.cfg.odds_api_key),
            "requests_remaining": odds_report.requests_remaining,
            "poly_events_raw": len(raw_poly_events),
            "poly_matches_parsed": len(parsed_matches),
            "poly_by_sport": poly_by_sport,
            "sharp_events_count": len(odds_report.events),
            "matched_events_count": matched_count,
            "trades_opened": trades_opened,
            "skip_counts": skip_counts,
        }
        await self.db.save_scan_summary(summary)
        logger.info(
            "SCAN COMPLETE: provider=%s sharp=%d poly_parsed=%d matched=%d opened=%d skips=%s",
            odds_report.provider_used, len(odds_report.events), len(parsed_matches),
            matched_count, trades_opened, skip_counts,
        )
        return summary


async def _amain() -> None:
    cfg = load_config("config.json")
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    bot = SportValueBot(cfg)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, bot.request_stop)
        except NotImplementedError:
            pass
    await bot.start()


if __name__ == "__main__":
    asyncio.run(_amain())
