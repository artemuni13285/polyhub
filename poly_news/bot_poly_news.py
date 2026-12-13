from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import BotConfig, FeedSource, load_config, load_feeds
from src.db import NewsDB
from src.feeds import FeedMonitor, NewsArticle, is_article_fresh
from src.indexer import MarketIndex, MarketMatch
from src.orderbook import get_mid_price
from src.polymarket_api import (
    ActiveMarket,
    PolymarketAPIError,
    PolymarketClient,
    evaluate_market_horizon,
    parse_market_resolution,
)
from src.sizing import evaluate_news_entry, evaluate_take_profit
from src.telegram_bot import (
    TelegramNewsBot,
    esc,
    format_position_win_potential_line,
    format_positions_portfolio_summary,
)
from src.vertex_ai import Stage1Verdict, Stage2Verdict, VertexAIClient, VertexAIError, get_blocking_skeptic_flags

logger = logging.getLogger("poly_news")


class PolyNewsBot:
    """Paper-mode Polymarket news sniper bot ('Снайпер фактов') with Google Vertex AI verification."""

    def __init__(self, cfg: BotConfig, feeds: list[FeedSource]) -> None:
        self.cfg = cfg
        self.feeds_cfg = feeds
        self.db = NewsDB(cfg.db_path)
        self.poly = PolymarketClient(
            timeout=cfg.http_timeout_seconds,
            clob_concurrency=cfg.clob_concurrency,
        )
        self.feed_monitor = FeedMonitor(
            feeds,
            timeout_seconds=cfg.feed_timeout_seconds,
            concurrency=cfg.feed_concurrency,
            max_entries_per_feed=cfg.max_entries_per_feed,
        )
        self.vertex = VertexAIClient(cfg.vertex)
        self.tg = TelegramNewsBot(cfg.telegram_bot_token, cfg.telegram_chat_id)
        self.index = MarketIndex()

        self._trade_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._consecutive_api_errors: int = 0
        self._geoblock: dict[str, Any] = {"blocked": True, "ip": "unknown", "country": "unknown", "region": ""}
        self._last_index_utc: datetime | None = None
        self._last_feed_poll_utc: datetime | None = None

    def _local_now(self) -> datetime:
        return datetime.now(timezone.utc).astimezone(self.cfg.tz)

    def _local_day_key(self) -> str:
        return self._local_now().strftime("%Y-%m-%d")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start_clients(self, connect_db: bool = True, start_tg: bool = True) -> None:
        if connect_db:
            await self.db.connect()
            await self.db.init_bot_state(
                self.cfg.bot_id,
                self.cfg.initial_balance_usd,
                day_key=self._local_day_key(),
            )
        await self.poly.start()
        await self.feed_monitor.start()
        await self.vertex.start()
        if start_tg:
            await self.tg.start()
            self._register_telegram_commands()

    async def close_clients(self) -> None:
        await self.tg.close()
        await self.vertex.close()
        await self.feed_monitor.close()
        await self.poly.close()
        await self.db.close()

    def _register_telegram_commands(self) -> None:
        self.tg.register_command("status", self._cmd_status)
        self.tg.register_command("positions", self._cmd_positions)
        self.tg.register_command("stats", self._cmd_stats)
        self.tg.register_command("last", self._cmd_last)
        self.tg.register_command("feeds", self._cmd_feeds)
        self.tg.register_command("pause", self._cmd_pause)
        self.tg.register_command("resume", self._cmd_resume)
        self.tg.register_command("start", self._cmd_status)
        self.tg.register_command("help", self._cmd_help)

    # ------------------------------------------------------------------
    # Stage 1: Market Indexer (NO LLM, every 15 minutes)
    # ------------------------------------------------------------------
    async def refresh_market_index(self) -> int:
        markets = await self.poly.fetch_active_markets(
            max_markets=self.cfg.gamma_max_markets_fetch,
            page_size=self.cfg.gamma_page_size,
            min_liquidity_usd=self.cfg.min_market_liquidity_usd,
            min_volume_usd=self.cfg.min_market_volume_usd,
            min_yes_price=self.cfg.min_yes_price,
            max_yes_price=self.cfg.max_yes_price,
        )
        count = self.index.rebuild(markets)
        self._last_index_utc = datetime.now(timezone.utc)
        self._consecutive_api_errors = 0
        logger.info("Индекс рынков обновлён: %d активных рынков", count)
        return count

    # ------------------------------------------------------------------
    # Stage 2: RSS Warm-up & Polling (NO LLM, every 60 seconds)
    # ------------------------------------------------------------------
    async def warmup_feeds_on_startup(self) -> tuple[int, int, int]:
        """Poll all feeds once on startup and mark existing articles as seen (no trading on stale news)."""
        articles = await self.feed_monitor.poll_all(use_conditional=False)
        self._last_feed_poll_utc = datetime.now(timezone.utc)
        rows = [
            (
                a.article_hash,
                a.title_hash,
                a.url,
                a.guid,
                a.source_name,
                a.title,
                a.published_at.isoformat(timespec="seconds") if a.published_at else None,
            )
            for a in articles
        ]
        seeded = await self.db.mark_articles_seen(rows)
        hs = self.feed_monitor.health_summary()
        logger.info(
            "Прогрев RSS-лент: живых %d/%d, запомнено %d текущих новостей (без торговли на старых)",
            hs["alive"],
            hs["total"],
            seeded,
        )
        return hs["alive"], hs["total"], seeded

    async def poll_feeds_and_process(self) -> dict[str, int]:
        """Fetch updates from all feeds, filter unseen fresh news, match locally, and run Vertex AI."""
        now_utc = datetime.now(timezone.utc)
        articles = await self.feed_monitor.poll_all(use_conditional=True)
        self._last_feed_poll_utc = now_utc

        summary = {
            "fetched": len(articles),
            "unseen": 0,
            "fresh": 0,
            "matched": 0,
            "skip_horizon": 0,
            "llm_checked": 0,
            "buys": 0,
        }
        if not articles:
            return summary

        # Ensure daily rollover before counting/processing
        await self._maybe_day_rollover()

        new_rows: list[tuple[str, str, str, str, str, str, str | None]] = []
        fresh_unseen: list[NewsArticle] = []

        # Deduplicate within the same poll batch as well as against SQLite seen_articles
        batch_hashes: set[str] = set()
        batch_titles: set[str] = set()

        for a in articles:
            if a.article_hash in batch_hashes or a.title_hash in batch_titles:
                continue
            if await self.db.is_article_seen(a.article_hash, a.title_hash, a.url):
                continue

            batch_hashes.add(a.article_hash)
            batch_titles.add(a.title_hash)
            new_rows.append(
                (
                    a.article_hash,
                    a.title_hash,
                    a.url,
                    a.guid,
                    a.source_name,
                    a.title,
                    a.published_at.isoformat(timespec="seconds") if a.published_at else None,
                )
            )
            summary["unseen"] += 1

            if is_article_fresh(a, now_utc=now_utc, max_age_minutes=self.cfg.max_article_age_minutes):
                fresh_unseen.append(a)
                summary["fresh"] += 1

        if new_rows:
            await self.db.mark_articles_seen(new_rows)
            await self.db.increment_articles_scanned(self.cfg.bot_id, len(new_rows))

        if not fresh_unseen:
            return summary

        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None or int(state.get("is_active", 0)) != 1:
            return summary

        for article in fresh_unseen:
            matches = self.index.match_article(
                title=article.title,
                summary=article.summary,
                min_rare_entity_matches=self.cfg.min_rare_entity_matches,
                min_bm25_score=self.cfg.min_bm25_score,
                top_k=self.cfg.max_candidate_markets_per_article,
            )
            if not matches:
                continue

            summary["matched"] += len(matches)
            for match in matches:
                action = await self.process_candidate_match(article, match)
                if action == "SKIP_HORIZON":
                    summary["skip_horizon"] += 1
                elif action is not None:
                    summary["llm_checked"] += 1
                    if action == "BUY":
                        summary["buys"] += 1

        return summary

    # ------------------------------------------------------------------
    # Stage 3 & 4: Two-stage Vertex AI + 5s delay + CLOB execution
    # ------------------------------------------------------------------
    async def process_candidate_match(
        self,
        article: NewsArticle,
        match: MarketMatch,
    ) -> str | None:
        """Run full 2-stage Vertex AI verification + delayed CLOB execution for one article-market match."""
        async with self._trade_lock:
            await self._maybe_day_rollover()
            state = await self.db.get_bot_state(self.cfg.bot_id)
            if state is None or int(state.get("is_active", 0)) != 1:
                return None

            market = match.market
            now_utc = datetime.now(timezone.utc)

            # Skip if already holding an OPEN position in this market
            if await self.db.has_open_position_for_condition(self.cfg.bot_id, market.condition_id):
                return None

            # Skip if market was checked by LLM within the last 45 minutes
            if await self.db.is_market_on_cooldown(
                self.cfg.bot_id,
                market.condition_id,
                self.cfg.market_cooldown_minutes,
                now_utc=now_utc,
            ):
                return None

            # Hard horizon filter BEFORE Stage 1 / Stage 2 Vertex AI (0 LLM tokens spent)
            horizon_ok, days_to_res, horizon_reason = evaluate_market_horizon(
                market.end_date,
                max_days=self.cfg.max_days_to_resolution,
                now_utc=now_utc,
            )
            if not horizon_ok:
                await self.db.set_market_cooldown(self.cfg.bot_id, market.condition_id, now_utc=now_utc)
                await self.db.log_signal(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_HORIZON",
                    condition_id=market.condition_id,
                    question=market.question,
                    side="NONE",
                    event_type="IRRELEVANT",
                    news_source=article.source_name,
                    news_title=article.title,
                    news_url=article.url,
                    market_vwap=market.yes_price,
                    model_name="",
                    tokens_in=0,
                    tokens_out=0,
                    est_cost_usd=0.0,
                    latency_ms=0,
                    note=f"horizon_rejected: {horizon_reason}",
                )
                logger.info(
                    "SKIP_HORIZON: %s (%s, days_to_resolution=%s)",
                    market.question[:65],
                    horizon_reason,
                    days_to_res,
                )
                return "SKIP_HORIZON"

            # Hard daily LLM budget fuse BEFORE Stage 1
            if int(state["llm_calls_today"]) >= self.cfg.vertex.max_llm_calls_per_day:
                await self._trigger_kill_switch(
                    f"LLM_DAILY_LIMIT ({state['llm_calls_today']}/{self.cfg.vertex.max_llm_calls_per_day})"
                )
                return None

            # Mark cooldown immediately so repeated headlines on same event don't re-trigger LLM
            await self.db.set_market_cooldown(self.cfg.bot_id, market.condition_id, now_utc=now_utc)

            pub_iso = (
                article.published_at.isoformat(timespec="seconds")
                if article.published_at
                else now_utc.isoformat(timespec="seconds")
            )
            logger.info(
                "Матчер: [%s] '%s' -> '%s' (hits=%s, bm25=%.2f)",
                article.source_name,
                article.title[:70],
                market.question[:70],
                ",".join(match.rare_entity_hits[:5]),
                match.bm25_score,
            )

            # --- STAGE 1: Fast JSON fact vs Resolution Criteria check (NO search) ---
            try:
                stage1 = await self.vertex.verify_stage1(
                    news_title=article.title,
                    news_summary=article.summary,
                    news_published_utc=pub_iso,
                    news_source=article.source_name,
                    market_question=market.question,
                    market_description=market.description,
                    yes_price=market.yes_price,
                    no_price=market.no_price,
                    market_end_date=market.end_date,
                )
                self._consecutive_api_errors = 0
            except (VertexAIError, ValueError) as exc:
                self._consecutive_api_errors += 1
                logger.warning("Vertex Stage 1 error (#%d): %s", self._consecutive_api_errors, exc)
                await self.evaluate_kill_switch()
                return None

            calls_after_s1 = await self.db.record_llm_usage(
                self.cfg.bot_id,
                calls=1,
                tokens_in=stage1.usage.tokens_in,
                tokens_out=stage1.usage.tokens_out,
                est_cost_usd=stage1.usage.est_cost_usd,
            )

            side_price = market.yes_price if stage1.affected_side == "YES" else market.no_price
            prelim_edge = stage1.estimated_prob - side_price

            s1_pass = (
                stage1.event_type in ("CONFIRMED_RESOLUTION", "STRONG_CATALYST")
                and stage1.affected_side in ("YES", "NO")
                and stage1.confidence >= self.cfg.vertex.stage1_min_confidence - 1e-9
                and prelim_edge >= self.cfg.vertex.stage1_min_prelim_edge - 1e-9
            )

            if not s1_pass:
                reason = (
                    f"type={stage1.event_type}, side={stage1.affected_side}, "
                    f"conf={stage1.confidence:.2f}, prelim_edge={prelim_edge:+.3f}"
                )
                await self.db.log_signal(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_LLM_FILTER",
                    condition_id=market.condition_id,
                    question=market.question,
                    side=stage1.affected_side,
                    event_type=stage1.event_type,
                    news_source=article.source_name,
                    news_title=article.title,
                    news_url=article.url,
                    stage1_prob=stage1.estimated_prob,
                    stage1_confidence=stage1.confidence,
                    market_vwap=side_price,
                    net_edge=prelim_edge,
                    summary_ru=stage1.summary_ru,
                    rule_check=stage1.rule_check,
                    model_name=stage1.usage.model_name,
                    tokens_in=stage1.usage.tokens_in,
                    tokens_out=stage1.usage.tokens_out,
                    est_cost_usd=stage1.usage.est_cost_usd,
                    latency_ms=stage1.usage.latency_ms,
                    note=f"stage1_rejected: {reason}",
                )
                logger.info("SKIP_LLM_FILTER: %s (%s)", market.question[:60], reason)
                if calls_after_s1 >= self.cfg.vertex.max_llm_calls_per_day:
                    await self._trigger_kill_switch(
                        f"LLM_DAILY_LIMIT ({calls_after_s1}/{self.cfg.vertex.max_llm_calls_per_day})"
                    )
                return "SKIP_LLM_FILTER"

            # Re-check daily LLM limit before Stage 2
            if calls_after_s1 >= self.cfg.vertex.max_llm_calls_per_day:
                await self.db.log_signal(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_LLM_FILTER",
                    condition_id=market.condition_id,
                    question=market.question,
                    side=stage1.affected_side,
                    event_type=stage1.event_type,
                    news_source=article.source_name,
                    news_title=article.title,
                    news_url=article.url,
                    stage1_prob=stage1.estimated_prob,
                    stage1_confidence=stage1.confidence,
                    summary_ru=stage1.summary_ru,
                    rule_check=stage1.rule_check,
                    model_name=stage1.usage.model_name,
                    tokens_in=stage1.usage.tokens_in,
                    tokens_out=stage1.usage.tokens_out,
                    est_cost_usd=stage1.usage.est_cost_usd,
                    latency_ms=stage1.usage.latency_ms,
                    note="llm_daily_limit_reached_before_stage2",
                )
                await self._trigger_kill_switch(
                    f"LLM_DAILY_LIMIT ({calls_after_s1}/{self.cfg.vertex.max_llm_calls_per_day})"
                )
                return "SKIP_LLM_FILTER"

            # --- STAGE 2: Devil's Advocate + Google Search Grounding ---
            try:
                stage2 = await self.vertex.verify_stage2_skeptic(
                    news_title=article.title,
                    news_summary=article.summary,
                    news_published_utc=pub_iso,
                    news_source=article.source_name,
                    market_question=market.question,
                    market_description=market.description,
                    yes_price=market.yes_price,
                    no_price=market.no_price,
                    stage1=stage1,
                    market_end_date=market.end_date,
                )
                self._consecutive_api_errors = 0
            except (VertexAIError, ValueError) as exc:
                self._consecutive_api_errors += 1
                logger.warning("Vertex Stage 2 error (#%d): %s", self._consecutive_api_errors, exc)
                await self.evaluate_kill_switch()
                return None

            calls_after_s2 = await self.db.record_llm_usage(
                self.cfg.bot_id,
                calls=1,
                tokens_in=stage2.usage.tokens_in,
                tokens_out=stage2.usage.tokens_out,
                est_cost_usd=stage2.usage.est_cost_usd,
            )

            total_in = stage1.usage.tokens_in + stage2.usage.tokens_in
            total_out = stage1.usage.tokens_out + stage2.usage.tokens_out
            total_cost = round(stage1.usage.est_cost_usd + stage2.usage.est_cost_usd, 6)
            total_latency = stage1.usage.latency_ms + stage2.usage.latency_ms
            model_label = (
                stage1.usage.model_name
                if stage1.usage.model_name == stage2.usage.model_name
                else f"{stage1.usage.model_name}+{stage2.usage.model_name}"
            )

            blocking_flags = get_blocking_skeptic_flags(stage2.risk_flags)
            if (not stage2.approve) or blocking_flags:
                reject_note = (
                    f"skeptic_hard_block flags={','.join(blocking_flags)} all_flags={','.join(stage2.risk_flags)}"
                    if blocking_flags
                    else f"skeptic_rejected flags={','.join(stage2.risk_flags)}"
                )
                await self.db.log_signal(
                    bot_id=self.cfg.bot_id,
                    action="SKIP_SKEPTIC",
                    condition_id=market.condition_id,
                    question=market.question,
                    side=stage1.affected_side,
                    event_type=stage1.event_type,
                    news_source=article.source_name,
                    news_title=article.title,
                    news_url=article.url,
                    stage1_prob=stage1.estimated_prob,
                    stage1_confidence=stage1.confidence,
                    adjusted_prob=stage2.adjusted_prob,
                    market_vwap=side_price,
                    summary_ru=stage1.summary_ru,
                    rule_check=stage1.rule_check,
                    skeptic_note_ru=stage2.skeptic_note_ru,
                    risk_flags=stage2.risk_flags,
                    grounding_urls=stage2.grounding_urls,
                    model_name=model_label,
                    tokens_in=total_in,
                    tokens_out=total_out,
                    est_cost_usd=total_cost,
                    latency_ms=total_latency,
                    note=reject_note,
                )
                logger.info(
                    "SKIP_SKEPTIC: %s | %s | %s",
                    market.question[:60],
                    reject_note,
                    stage2.skeptic_note_ru[:100],
                )
                if calls_after_s2 >= self.cfg.vertex.max_llm_calls_per_day:
                    await self._trigger_kill_switch(
                        f"LLM_DAILY_LIMIT ({calls_after_s2}/{self.cfg.vertex.max_llm_calls_per_day})"
                    )
                return "SKIP_SKEPTIC"

            # --- STAGE 4: 5-second realistic execution delay + live CLOB orderbook ---
            delay_s = self.cfg.execution.execution_delay_seconds
            if delay_s > 0:
                await asyncio.sleep(delay_s)

            # Re-verify bot active & no duplicate position after sleep
            state_now = await self.db.get_bot_state(self.cfg.bot_id)
            if state_now is None or int(state_now.get("is_active", 0)) != 1:
                return None
            if await self.db.has_open_position_for_condition(self.cfg.bot_id, market.condition_id):
                return None

            token_id = market.yes_token_id if stage1.affected_side == "YES" else market.no_token_id
            try:
                book = await self.poly.get_orderbook(token_id)
                self._consecutive_api_errors = 0
            except PolymarketAPIError as exc:
                self._consecutive_api_errors += 1
                logger.warning("CLOB /book error (#%d): %s", self._consecutive_api_errors, exc)
                await self.evaluate_kill_switch()
                return None

            open_exposure = await self.db.get_total_open_exposure_usd(self.cfg.bot_id)
            cash_usd = float(state_now["cash_usd"])
            realized_equity = cash_usd + open_exposure

            ev = evaluate_news_entry(
                book,
                event_type=stage1.event_type,
                adjusted_prob=stage2.adjusted_prob,
                current_equity_usd=realized_equity,
                cash_usd=cash_usd,
                current_total_exposure_usd=open_exposure,
                cfg=self.cfg.execution,
            )

            if not ev.eligible:
                await self.db.log_signal(
                    bot_id=self.cfg.bot_id,
                    action=ev.action,
                    condition_id=market.condition_id,
                    question=market.question,
                    side=stage1.affected_side,
                    event_type=stage1.event_type,
                    news_source=article.source_name,
                    news_title=article.title,
                    news_url=article.url,
                    stage1_prob=stage1.estimated_prob,
                    stage1_confidence=stage1.confidence,
                    adjusted_prob=stage2.adjusted_prob,
                    market_vwap=ev.vwap,
                    effective_price=ev.effective_price,
                    net_edge=ev.net_edge,
                    summary_ru=stage1.summary_ru,
                    rule_check=stage1.rule_check,
                    skeptic_note_ru=stage2.skeptic_note_ru,
                    risk_flags=stage2.risk_flags,
                    grounding_urls=stage2.grounding_urls,
                    model_name=model_label,
                    tokens_in=total_in,
                    tokens_out=total_out,
                    est_cost_usd=total_cost,
                    latency_ms=total_latency,
                    note=ev.reason,
                )
                logger.info("%s: %s (%s)", ev.action, market.question[:60], ev.reason)
                return ev.action

            assert ev.vwap is not None and ev.effective_price is not None and ev.net_edge is not None
            _, cash_after = await self.db.open_position_and_log_buy(
                bot_id=self.cfg.bot_id,
                condition_id=market.condition_id,
                event_slug=market.event_slug,
                question=market.question,
                side=stage1.affected_side,
                token_id=token_id,
                event_type=stage1.event_type,
                news_title=article.title,
                news_url=article.url,
                news_source=article.source_name,
                stage1_prob=stage1.estimated_prob,
                stage1_confidence=stage1.confidence,
                adjusted_prob=stage2.adjusted_prob,
                entry_vwap=ev.vwap,
                effective_price=ev.effective_price,
                net_edge=ev.net_edge,
                shares=ev.shares,
                cost_usd=ev.size_usd,
                fee_usd=ev.fee_usd,
                summary_ru=stage1.summary_ru,
                rule_check=stage1.rule_check,
                skeptic_note_ru=stage2.skeptic_note_ru,
                risk_flags=stage2.risk_flags,
                grounding_urls=stage2.grounding_urls,
                model_name=model_label,
                tokens_in=total_in,
                tokens_out=total_out,
                est_cost_usd=total_cost,
                latency_ms=total_latency,
                note=f"spread={ev.spread:.4f} depth3c=${ev.depth_within_cap_usd:.2f}",
            )

            logger.info(
                "BUY %s [%s] %s | P=%.1f%% VWAP=$%.3f edge=+%.1f%% size=$%.2f",
                stage1.affected_side,
                stage1.event_type,
                market.question[:65],
                stage2.adjusted_prob * 100.0,
                ev.vwap,
                ev.net_edge * 100.0,
                ev.size_usd,
            )

            await self.tg.notify_buy(
                question=market.question,
                side=stage1.affected_side,
                event_type=stage1.event_type,
                news_source=article.source_name,
                news_title=article.title,
                news_url=article.url,
                summary_ru=stage1.summary_ru,
                rule_check=stage1.rule_check,
                skeptic_note_ru=stage2.skeptic_note_ru,
                grounding_urls=stage2.grounding_urls,
                adjusted_prob=stage2.adjusted_prob,
                vwap=ev.vwap,
                effective_price=ev.effective_price,
                spread=ev.spread,
                net_edge=ev.net_edge,
                size_usd=ev.size_usd,
                shares=ev.shares,
                fee_usd=ev.fee_usd,
                cash_after=cash_after,
                total_latency_ms=total_latency,
                execution_delay_s=delay_s,
            )

            if calls_after_s2 >= self.cfg.vertex.max_llm_calls_per_day:
                await self._trigger_kill_switch(
                    f"LLM_DAILY_LIMIT ({calls_after_s2}/{self.cfg.vertex.max_llm_calls_per_day})"
                )
            return "BUY"

    # ------------------------------------------------------------------
    # Exits: Gamma Expiration + Smart Take-Profit (every 15 minutes)
    # ------------------------------------------------------------------
    async def check_exits(self) -> dict[str, int]:
        """Check open positions for (1) Gamma closed resolution and (2) STRONG_CATALYST Take-Profit."""
        counts = {"resolved": 0, "take_profit": 0}
        async with self._trade_lock:
            await self._maybe_day_rollover()
            open_positions = await self.db.get_open_positions(self.cfg.bot_id)
            if not open_positions:
                return counts

            # 1. Gamma expiration check (`closed=true`)
            cids = [str(p["condition_id"]) for p in open_positions]
            closed_map = await self.poly.fetch_closed_markets_by_condition_ids(cids)

            remaining_open: list[dict[str, Any]] = []
            for pos in open_positions:
                raw_closed = closed_map.get(str(pos["condition_id"]))
                settlement = (
                    parse_market_resolution(raw_closed, str(pos["side"]))
                    if raw_closed is not None
                    else None
                )
                if settlement is not None:
                    payout, pnl, cash_after = await self.db.close_position_resolve(
                        bot_id=self.cfg.bot_id,
                        position=pos,
                        settlement_price=settlement,
                        note=f"gamma_closed settlement={settlement:.2f}",
                    )
                    counts["resolved"] += 1
                    logger.info(
                        "RESOLVE %s %s -> $%.2f | PnL=%+.2f$",
                        pos["side"],
                        str(pos["question"])[:60],
                        settlement,
                        pnl,
                    )
                    await self.tg.notify_resolve(
                        question=str(pos["question"]),
                        side=str(pos["side"]),
                        event_type=str(pos["event_type"]),
                        settlement_price=settlement,
                        shares=float(pos["shares"]),
                        cost_usd=float(pos["cost_usd"]),
                        payout_usd=payout,
                        pnl_usd=pnl,
                        cash_after=cash_after,
                    )
                else:
                    remaining_open.append(pos)

            # 2. Smart Take-Profit for STRONG_CATALYST ONLY
            for pos in remaining_open:
                if str(pos["event_type"]) != "STRONG_CATALYST":
                    continue
                try:
                    book = await self.poly.get_orderbook(str(pos["token_id"]))
                except Exception as exc:
                    logger.warning("TP book fetch failed for %s: %s", pos["token_id"], exc)
                    continue

                tp = evaluate_take_profit(
                    book,
                    event_type=str(pos["event_type"]),
                    adjusted_prob=float(pos["adjusted_prob"]),
                    shares=float(pos["shares"]),
                    cost_usd=float(pos["cost_usd"]),
                    cfg=self.cfg.execution,
                )
                if tp.should_exit and tp.sell_vwap is not None:
                    net_proc, pnl, cash_after = await self.db.close_position_take_profit(
                        bot_id=self.cfg.bot_id,
                        position=pos,
                        sell_vwap=tp.sell_vwap,
                        net_proceeds_usd=tp.net_proceeds_usd,
                        fee_usd=tp.fee_usd,
                        note=f"tp_bid={tp.best_bid:.3f} sell_vwap={tp.sell_vwap:.3f} profit=+{tp.net_profit_pct * 100:.1f}%",
                    )
                    counts["take_profit"] += 1
                    logger.info(
                        "TAKE_PROFIT %s %s | sell_vwap=$%.3f PnL=+%.2f$ (+%.1f%%)",
                        pos["side"],
                        str(pos["question"])[:60],
                        tp.sell_vwap,
                        pnl,
                        tp.net_profit_pct * 100.0,
                    )
                    await self.tg.notify_take_profit(
                        question=str(pos["question"]),
                        side=str(pos["side"]),
                        entry_vwap=float(pos["entry_vwap"]),
                        sell_vwap=tp.sell_vwap,
                        shares=float(pos["shares"]),
                        cost_usd=float(pos["cost_usd"]),
                        net_proceeds_usd=net_proc,
                        fee_usd=tp.fee_usd,
                        pnl_usd=pnl,
                        profit_pct=tp.net_profit_pct,
                        cash_after=cash_after,
                    )

        if counts["resolved"] > 0 or counts["take_profit"] > 0:
            await self.evaluate_kill_switch()
        return counts

    # ------------------------------------------------------------------
    # Portfolio Snapshot & Realized-PnL Kill-Switch (every 60s)
    # ------------------------------------------------------------------
    async def _maybe_day_rollover(self) -> bool:
        open_cost = await self.db.get_total_open_exposure_usd(self.cfg.bot_id)
        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None:
            return False
        realized_eq = float(state["cash_usd"]) + open_cost
        return await self.db.ensure_day_rollover(
            self.cfg.bot_id,
            current_day_key=self._local_day_key(),
            current_realized_equity_usd=realized_eq,
        )

    async def compute_portfolio_snapshot(self, fetch_mtm_mid: bool = True) -> dict[str, Any]:
        """Compute realized equity (Kill-Switch basis) and reference mid-price MTM.

        Realized capital = cash_usd + sum(open positions cost_usd).
        Kill-Switch NEVER reacts to instantaneous bid-ask spreads of open positions.
        """
        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None:
            raise RuntimeError("Bot state missing")

        open_positions = await self.db.get_open_positions(self.cfg.bot_id)

        async def _mark_pos(pos: dict[str, Any]) -> tuple[dict[str, Any], float, float]:
            fallback = float(pos["entry_vwap"])
            if not fetch_mtm_mid:
                return pos, fallback, float(pos["cost_usd"])
            try:
                book = await self.poly.get_orderbook(str(pos["token_id"]))
                mid = get_mid_price(book, fallback_price=fallback)
            except Exception:
                mid = fallback
            return pos, mid, float(pos["shares"]) * mid

        marked = await asyncio.gather(*(_mark_pos(p) for p in open_positions)) if open_positions else []

        cash_usd = float(state["cash_usd"])
        positions_cost = sum(float(p["cost_usd"]) for p in open_positions)
        positions_mid_value = sum(m[2] for m in marked)

        realized_equity_usd = cash_usd + positions_cost
        mtm_mid_equity_usd = cash_usd + positions_mid_value
        unrealized_mid_pnl_usd = positions_mid_value - positions_cost
        unrealized_mid_pnl_pct = (unrealized_mid_pnl_usd / positions_cost * 100.0) if positions_cost > 0 else 0.0

        initial_bal = float(state["initial_balance_usd"])
        peak_equity = max(float(state["peak_equity_usd"]), realized_equity_usd)
        daily_start = float(state["daily_start_equity_usd"])

        if peak_equity > float(state["peak_equity_usd"]) + 1e-6:
            await self.db.update_peak_equity(self.cfg.bot_id, peak_equity)

        daily_realized_pnl_usd = realized_equity_usd - daily_start
        total_realized_pnl_usd = realized_equity_usd - initial_bal
        realized_drawdown_pct = ((peak_equity - realized_equity_usd) / peak_equity * 100.0) if peak_equity > 0 else 0.0

        return {
            "state": state,
            "marked_positions": marked,
            "cash_usd": cash_usd,
            "positions_count": len(open_positions),
            "positions_cost": positions_cost,
            "positions_mid_value": positions_mid_value,
            "realized_equity_usd": realized_equity_usd,
            "mtm_mid_equity_usd": mtm_mid_equity_usd,
            "unrealized_mid_pnl_usd": unrealized_mid_pnl_usd,
            "unrealized_mid_pnl_pct": unrealized_mid_pnl_pct,
            "peak_equity_usd": peak_equity,
            "daily_realized_pnl_usd": daily_realized_pnl_usd,
            "total_realized_pnl_usd": total_realized_pnl_usd,
            "realized_drawdown_pct": realized_drawdown_pct,
        }

    async def _trigger_kill_switch(self, reason: str) -> None:
        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
        state = snap["state"]
        if int(state.get("is_active", 0)) != 1:
            return
        await self.db.set_bot_active(self.cfg.bot_id, False, pause_reason=reason)
        logger.error("KILL-SWITCH ACTIVATED: %s", reason)
        await self.tg.notify_kill_switch(
            reason=reason,
            cash_usd=snap["cash_usd"],
            realized_equity_usd=snap["realized_equity_usd"],
            daily_realized_pnl_usd=snap["daily_realized_pnl_usd"],
            drawdown_pct=snap["realized_drawdown_pct"],
            llm_calls_today=int(state.get("llm_calls_today", 0)),
            max_llm_calls=self.cfg.vertex.max_llm_calls_per_day,
        )

    async def evaluate_kill_switch(self) -> str | None:
        """Strictly realized-PnL Kill-Switch + 5 API errors + daily LLM cap."""
        await self._maybe_day_rollover()
        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
        state = snap["state"]
        if int(state.get("is_active", 0)) != 1:
            return None

        ks = self.cfg.kill_switch
        reason: str | None = None

        if snap["daily_realized_pnl_usd"] <= -ks.max_daily_realized_loss_usd - 1e-9:
            reason = (
                f"DAILY_REALIZED_LOSS ({snap['daily_realized_pnl_usd']:+.2f}$ <= "
                f"-${ks.max_daily_realized_loss_usd:.2f})"
            )
        elif snap["realized_drawdown_pct"] >= ks.max_realized_drawdown_pct * 100.0 - 1e-9:
            reason = (
                f"REALIZED_DRAWDOWN (-{snap['realized_drawdown_pct']:.2f}% >= "
                f"-{ks.max_realized_drawdown_pct * 100.0:.1f}%)"
            )
        elif self._consecutive_api_errors >= ks.max_consecutive_api_errors:
            reason = (
                f"CONSECUTIVE_API_ERRORS ({self._consecutive_api_errors}/"
                f"{ks.max_consecutive_api_errors})"
            )
        elif int(state.get("llm_calls_today", 0)) >= self.cfg.vertex.max_llm_calls_per_day:
            reason = (
                f"LLM_DAILY_LIMIT ({state['llm_calls_today']}/"
                f"{self.cfg.vertex.max_llm_calls_per_day})"
            )

        if reason:
            await self._trigger_kill_switch(reason)
        return reason

    async def _maybe_send_daily_summary(self) -> None:
        local_now = self._local_now()
        if (local_now.hour, local_now.minute) < (self.cfg.daily_summary_hour, self.cfg.daily_summary_minute):
            return
        today_str = local_now.strftime("%Y-%m-%d")
        last_sent = await self.db.get_meta(self.cfg.bot_id, "last_daily_summary_date")
        if last_sent == today_str:
            return

        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
        stats = await self.db.get_stats(self.cfg.bot_id)
        hs = self.feed_monitor.health_summary()
        await self.tg.notify_daily_summary(
            date_str=today_str,
            snapshot=snap,
            stats=stats,
            indexed_markets=self.index.size,
            feeds_alive=hs["alive"],
            feeds_total=hs["total"],
        )
        await self.db.set_meta(self.cfg.bot_id, "last_daily_summary_date", today_str)

    # ------------------------------------------------------------------
    # Telegram Commands (owner-only)
    # ------------------------------------------------------------------
    async def _cmd_status(self, _args: str) -> str:
        await self._maybe_day_rollover()
        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
        st = snap["state"]
        hs = self.feed_monitor.health_summary()
        is_active = int(st.get("is_active", 0)) == 1
        status_txt = "🟢 ACTIVE" if is_active else f"⏸ PAUSED ({esc(st.get('pause_reason'))})"
        geo_txt = "🔴 BLOCKED" if self._geoblock.get("blocked", True) else "🟢 ALLOWED"
        return (
            f"🎯 <b>Статус «Снайпер фактов»</b> (<code>{esc(self.cfg.bot_id)}</code>)\n\n"
            f"<b>Состояние:</b> {status_txt}\n"
            f"<b>Свободный кэш:</b> ${snap['cash_usd']:,.2f}\n"
            f"<b>Баланс (себест. + реал. PnL):</b> ${snap['realized_equity_usd']:,.2f} "
            f"(день {snap['daily_realized_pnl_usd']:+.2f}$, всего {snap['total_realized_pnl_usd']:+.2f}$)\n"
            f"<b>Справочный MTM (mid):</b> ${snap['mtm_mid_equity_usd']:,.2f} "
            f"(нереал. {snap['unrealized_mid_pnl_usd']:+.2f}$ / {snap['unrealized_mid_pnl_pct']:+.1f}%)\n"
            f"<b>Открыто позиций:</b> {snap['positions_count']} шт. (${snap['positions_cost']:,.2f} / лимит ${self.cfg.execution.max_total_exposure_usd:,.0f})\n"
            f"<b>Просадка (реал.):</b> -{snap['realized_drawdown_pct']:.2f}%\n\n"
            f"<b>Индекс рынков:</b> {self.index.size} | <b>RSS-ленты:</b> {hs['alive']}/{hs['total']}\n"
            f"<b>Модель Vertex AI:</b> <code>{esc(self.cfg.vertex.stage1_model)}</code> ({esc(self.cfg.vertex.location)})\n"
            f"<b>Расход LLM сегодня:</b> {int(st['llm_calls_today'])}/{self.cfg.vertex.max_llm_calls_per_day} выз. "
            f"({int(st['llm_tokens_in_today']):,}/{int(st['llm_tokens_out_today']):,} ток., ~${float(st['llm_cost_today_usd']):.4f})\n"
            f"<b>Новостей просмотрено сегодня:</b> {int(st['articles_scanned_today'])}\n"
            f"<b>Geoblock IP:</b> {geo_txt} (<code>{esc(self._geoblock.get('ip'))}</code>)"
        )

    async def _cmd_positions(self, _args: str) -> str:
        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
        marked = snap["marked_positions"]
        if not marked:
            return "📭 Открытых позиций сейчас нет."
        lines = [f"📂 <b>Открытые позиции ({len(marked)} шт.):</b>\n"]
        total_cost = 0.0
        total_shares = 0.0
        for i, (pos, mid, cur_val) in enumerate(marked, 1):
            cost = float(pos["cost_usd"])
            shares = float(pos["shares"])
            total_cost += cost
            total_shares += shares
            unr = cur_val - cost
            unr_pct = (unr / cost * 100.0) if cost > 0 else 0.0
            badge = "✅ CONF" if pos["event_type"] == "CONFIRMED_RESOLUTION" else "⚡ CAT"
            win_line = format_position_win_potential_line(shares=shares, cost_usd=cost)
            lines.append(
                f"{i}. [{badge}] <b>{esc(pos['side'])}</b> — {esc(str(pos['question'])[:85])}\n"
                f"   Вход VWAP ${float(pos['entry_vwap']):.3f} | Mid ${mid:.3f} | P={float(pos['adjusted_prob']) * 100:.0f}%\n"
                f"   Размер ${cost:.2f} → MTM ${cur_val:.2f} ({unr:+.2f}$ / {unr_pct:+.1f}%)\n"
                f"   {win_line}\n"
                f"   Новость ({esc(pos['news_source'])}): {esc(str(pos['news_title'])[:90])}"
            )
        lines.append(f"\n{format_positions_portfolio_summary(total_cost_usd=total_cost, total_shares=total_shares)}")
        return "\n".join(lines)

    async def _cmd_stats(self, _args: str) -> str:
        stats = await self.db.get_stats(self.cfg.bot_id)
        ac = stats["action_counts"]
        bt = stats["by_type"]
        ob = stats["open_by_type"]

        def _fmt_bucket(name: str, key: str) -> str:
            b = bt.get(key, {"closed": 0, "wins": 0, "losses": 0, "pnl": 0.0})
            wr = (b["wins"] / b["closed"] * 100.0) if b["closed"] > 0 else 0.0
            return (
                f"• <b>{name}:</b> открыто {ob.get(key, 0)}, закрыто {b['closed']} "
                f"(W:{b['wins']}/L:{b['losses']}, WR {wr:.1f}%, PnL {b['pnl']:+.2f}$)"
            )

        return (
            f"📈 <b>Статистика «Снайпер фактов»</b>\n\n"
            f"<b>Закрыто сделок:</b> {stats['total_closed']} "
            f"(W:{stats['total_wins']} / L:{stats['total_losses']}, WR <b>{stats['winrate_pct']:.1f}%</b>)\n"
            f"<b>Выходы:</b> TP={stats['tp_closes']} | RESOLVE={stats['resolve_closes']}\n"
            f"<b>Реализованный PnL:</b> <b>{stats['total_realized_pnl_usd']:+.2f}$</b>\n\n"
            f"<b>Разбивка по типу сигнала:</b>\n"
            f"{_fmt_bucket('CONFIRMED_RESOLUTION', 'CONFIRMED_RESOLUTION')}\n"
            f"{_fmt_bucket('STRONG_CATALYST', 'STRONG_CATALYST')}\n\n"
            f"<b>Фильтры (SKIP_*):</b>\n"
            f"• BUY: {ac.get('BUY', 0)}\n"
            f"• SKIP_HORIZON: {ac.get('SKIP_HORIZON', 0)}\n"
            f"• SKIP_LLM_FILTER: {ac.get('SKIP_LLM_FILTER', 0)}\n"
            f"• SKIP_SKEPTIC: {ac.get('SKIP_SKEPTIC', 0)}\n"
            f"• SKIP_SPREAD: {ac.get('SKIP_SPREAD', 0)}\n"
            f"• SKIP_LIQUIDITY: {ac.get('SKIP_LIQUIDITY', 0)}\n"
            f"• SKIP_EDGE: {ac.get('SKIP_EDGE', 0)}\n"
            f"<b>Всего расход Vertex AI:</b> ~${stats['total_llm_cost_usd']:.4f}"
        )

    async def _cmd_last(self, _args: str) -> str:
        rows = await self.db.get_last_llm_signals(self.cfg.bot_id, limit=5)
        if not rows:
            return "🔎 До Vertex AI пока не дошла ни одна новость."
        lines = ["🧠 <b>Последние 5 проверок Vertex AI:</b>\n"]
        for i, r in enumerate(rows, 1):
            ts = str(r.get("timestamp") or "")[5:16].replace("T", " ")
            act = str(r.get("action") or "")
            etype = str(r.get("event_type") or "-")
            side = str(r.get("side") or "-")
            q = str(r.get("question") or "")[:75]
            title = str(r.get("news_title") or "")[:75]
            src = str(r.get("news_source") or "")
            s1_txt = str(r.get("summary_ru") or "")[:140]
            s2_txt = str(r.get("skeptic_note_ru") or "")[:140]
            note = str(r.get("note") or "")[:100]
            extra = f"\n   Скептик: {esc(s2_txt)}" if s2_txt else ""
            lines.append(
                f"{i}. <b>{esc(act)}</b> ({esc(ts)} UTC) | {esc(etype)}/{esc(side)}\n"
                f"   Рынок: {esc(q)}\n"
                f"   Новость ({esc(src)}): {esc(title)}\n"
                f"   LLM: {esc(s1_txt)}{extra}\n"
                f"   Причина: <code>{esc(note)}</code>"
            )
        return "\n".join(lines)

    async def _cmd_feeds(self, _args: str) -> str:
        hs = self.feed_monitor.health_summary()
        lines = [
            f"📡 <b>Состояние RSS-лент:</b> {hs['alive']}/{hs['total']} живых "
            f"(ошибок: {hs['errored_count']})\n"
        ]
        by_cat: dict[str, tuple[int, int]] = {}
        for h in self.feed_monitor.health.values():
            ok_c, tot_c = by_cat.get(h.category, (0, 0))
            by_cat[h.category] = (ok_c + (1 if h.consecutive_errors == 0 and h.total_ok > 0 else 0), tot_c + 1)
        for cat, (ok_c, tot_c) in sorted(by_cat.items()):
            lines.append(f"• <code>{esc(cat)}</code>: {ok_c}/{tot_c}")

        if hs["errored"]:
            lines.append("\n<b>Ленты с ошибками:</b>")
            for h in hs["errored"][:10]:
                lines.append(
                    f"• {esc(h.name)}: {esc(h.last_error)} (подряд: {h.consecutive_errors})"
                )
        return "\n".join(lines)

    async def _cmd_pause(self, _args: str) -> str:
        await self.db.set_bot_active(self.cfg.bot_id, False, pause_reason="MANUAL_PAUSE")
        return "⏸ Бот <code>poly_news</code> поставлен на паузу. Новые входы остановлены. Для запуска: /resume"

    async def _cmd_resume(self, _args: str) -> str:
        self._consecutive_api_errors = 0
        await self.db.set_bot_active(self.cfg.bot_id, True, pause_reason=None)
        return "▶️ Бот <code>poly_news</code> возобновлён (ACTIVE). Счётчик ошибок API сброшен."

    async def _cmd_help(self, _args: str) -> str:
        return (
            "🎯 <b>Команды «Снайпер фактов» (poly_news):</b>\n"
            "/status — баланс, кэш, MTM, индекс рынков, расход LLM\n"
            "/positions — открытые позиции и причина входа\n"
            "/stats — винрейт, PnL, разбивка CONFIRMED vs CATALYST, SKIP_*\n"
            "/last — последние 5 новостей, дошедших до Vertex AI\n"
            "/feeds — состояние RSS-лент\n"
            "/pause — пауза торговли\n"
            "/resume — возобновить торговлю"
        )

    # ------------------------------------------------------------------
    # Background loops & Runner
    # ------------------------------------------------------------------
    async def _sleep_cancelable(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _loop_index_refresh(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep_cancelable(self.cfg.index_refresh_interval_seconds)
            if self._stop_event.is_set():
                break
            try:
                await self.refresh_market_index()
            except Exception as exc:
                self._consecutive_api_errors += 1
                logger.warning("Ошибка обновления индекса рынков (#%d): %s", self._consecutive_api_errors, exc)
                await self.evaluate_kill_switch()

    async def _loop_feed_poll(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep_cancelable(self.cfg.feed_poll_interval_seconds)
            if self._stop_event.is_set():
                break
            try:
                res = await self.poll_feeds_and_process()
                if res["unseen"] > 0 or res["matched"] > 0:
                    logger.info(
                        "RSS цикл: fetched=%d unseen=%d fresh=%d matched=%d llm=%d buys=%d",
                        res["fetched"],
                        res["unseen"],
                        res["fresh"],
                        res["matched"],
                        res["llm_checked"],
                        res["buys"],
                    )
            except Exception as exc:
                logger.exception("Неожиданная ошибка в цикле опроса RSS: %s", exc)

    async def _loop_exits(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep_cancelable(self.cfg.exit_check_interval_seconds)
            if self._stop_event.is_set():
                break
            try:
                res = await self.check_exits()
                if res["resolved"] or res["take_profit"]:
                    logger.info(
                        "Проверка выходов: resolved=%d take_profit=%d",
                        res["resolved"],
                        res["take_profit"],
                    )
            except Exception as exc:
                logger.warning("Ошибка проверки выходов: %s", exc)

    async def _loop_kill_switch_and_summary(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep_cancelable(self.cfg.kill_switch_interval_seconds)
            if self._stop_event.is_set():
                break
            try:
                await self.evaluate_kill_switch()
                await self._maybe_send_daily_summary()
            except Exception as exc:
                logger.warning("Ошибка Kill-Switch / Daily Summary: %s", exc)

    async def run_forever(self) -> None:
        await self.start_clients(connect_db=True, start_tg=True)
        try:
            self._geoblock = await self.poly.check_geoblock()
            logger.info("Geoblock: %s", self._geoblock)

            indexed_count = await self.refresh_market_index()
            alive_feeds, total_feeds, _ = await self.warmup_feeds_on_startup()

            snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
            st = snap["state"]
            await self.tg.notify_startup(
                bot_id=self.cfg.bot_id,
                geoblock=self._geoblock,
                vertex_model=self.cfg.vertex.stage1_model,
                vertex_location=self.cfg.vertex.location,
                indexed_markets_count=indexed_count,
                feeds_alive=alive_feeds,
                feeds_total=total_feeds,
                cash_usd=snap["cash_usd"],
                realized_equity_usd=snap["realized_equity_usd"],
                is_active=int(st.get("is_active", 0)) == 1,
                pause_reason=st.get("pause_reason"),
            )

            tasks = [
                asyncio.create_task(self._loop_index_refresh(), name="index_refresh"),
                asyncio.create_task(self._loop_feed_poll(), name="feed_poll"),
                asyncio.create_task(self._loop_exits(), name="exit_check"),
                asyncio.create_task(self._loop_kill_switch_and_summary(), name="kill_switch"),
                asyncio.create_task(self.tg.run_polling_loop(self._stop_event), name="tg_polling"),
            ]

            await self._stop_event.wait()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await self.close_clients()

    def request_stop(self) -> None:
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Live Dry-Run (1 index cycle + live feeds + 1 Vertex AI Search Grounding test)
    # ------------------------------------------------------------------
    async def run_dry_run(self) -> None:
        await self.start_clients(connect_db=False, start_tg=False)
        try:
            print("=== DRY-RUN: poly_news (Paper Mode, NO DB writes, NO orders) ===")
            geo = await self.poly.check_geoblock()
            print(f"[1/4] Geoblock: {geo}")

            idx_count = await self.refresh_market_index()
            print(f"[2/4] Active non-sports markets indexed: {idx_count}")
            for m in self.index.all_markets()[:5]:
                print(
                    f"      - YES={m.yes_price:.3f} liq=${m.liquidity_usd:,.0f} vol=${m.volume_usd:,.0f} | {m.question[:80]}"
                )

            articles = await self.feed_monitor.poll_all(use_conditional=False)
            hs = self.feed_monitor.health_summary()
            now_utc = datetime.now(timezone.utc)
            fresh = [a for a in articles if is_article_fresh(a, now_utc=now_utc, max_age_minutes=self.cfg.max_article_age_minutes)]
            print(
                f"[3/4] Live RSS feeds: {hs['alive']}/{hs['total']} alive "
                f"(errors={hs['errored_count']}), total_items={len(articles)}, fresh<=90m={len(fresh)}"
            )
            if hs["errored"]:
                for h in hs["errored"]:
                    print(f"      WARN feed error: {h.name} -> {h.last_error}")

            live_pairs: list[tuple[NewsArticle, MarketMatch]] = []
            for art in fresh:
                ms = self.index.match_article(
                    title=art.title,
                    summary=art.summary,
                    min_rare_entity_matches=self.cfg.min_rare_entity_matches,
                    min_bm25_score=self.cfg.min_bm25_score,
                    top_k=1,
                )
                if ms:
                    live_pairs.append((art, ms[0]))
            print(f"      Lexical matcher hits on fresh articles: {len(live_pairs)}")
            for art, m in live_pairs[:5]:
                print(
                    f"      * [{art.source_name}] '{art.title[:65]}' -> '{m.market.question[:65]}' "
                    f"(hits={m.rare_entity_hits}, bm25={m.bm25_score:.2f})"
                )

            # [4/4] Live Vertex AI Stage 1 + Stage 2 (Google Search Grounding) test
            if not self.vertex.is_configured:
                print("[4/4] Vertex AI credentials not configured in local env — skipping live LLM call.")
                return

            if live_pairs:
                test_art, test_match = live_pairs[0]
                test_mkt = test_match.market
                test_pub = (
                    test_art.published_at.isoformat(timespec="seconds")
                    if test_art.published_at
                    else now_utc.isoformat(timespec="seconds")
                )
                print(f"[4/4] Live Vertex AI test on REAL matched pair: {test_mkt.question[:75]}")
            else:
                test_mkt = self.index.all_markets()[0] if self.index.size > 0 else ActiveMarket(
                    condition_id="dryrun_cid",
                    market_id="0",
                    slug="fed-rate-dryrun",
                    event_slug="fed-rate-dryrun",
                    event_title="Fed Interest Rates",
                    question="Will the Fed cut interest rates at its next FOMC meeting?",
                    description="Resolves YES if the Federal Reserve officially cuts the federal funds target range.",
                    yes_token_id="1",
                    no_token_id="2",
                    yes_price=0.50,
                    no_price=0.50,
                    liquidity_usd=100000.0,
                    volume_usd=500000.0,
                )
                test_art = NewsArticle(
                    article_hash="dryrun",
                    title_hash="dryrun",
                    url="https://www.federalreserve.gov/",
                    guid="dryrun",
                    source_id="dryrun",
                    source_name="DryRun Probe",
                    category="finance",
                    tier=1,
                    title=f"Latest update regarding: {test_mkt.question}",
                    summary="Dry-run verification probe testing Vertex AI Stage 1 + Stage 2 Google Search Grounding.",
                    published_at=now_utc,
                )
                test_pub = now_utc.isoformat(timespec="seconds")
                print(f"[4/4] Live Vertex AI test (synthetic probe on live market): {test_mkt.question[:75]}")

            s1 = await self.vertex.verify_stage1(
                news_title=test_art.title,
                news_summary=test_art.summary,
                news_published_utc=test_pub,
                news_source=test_art.source_name,
                market_question=test_mkt.question,
                market_description=test_mkt.description,
                yes_price=test_mkt.yes_price,
                no_price=test_mkt.no_price,
            )
            print(
                f"      Stage 1 OK: model={s1.usage.model_name} latency={s1.usage.latency_ms}ms "
                f"tok={s1.usage.tokens_in}/{s1.usage.tokens_out} cost=${s1.usage.est_cost_usd:.5f}\n"
                f"      -> event_type={s1.event_type} side={s1.affected_side} prob={s1.estimated_prob:.2f} "
                f"conf={s1.confidence:.2f} | {s1.summary_ru}"
            )

            s2 = await self.vertex.verify_stage2_skeptic(
                news_title=test_art.title,
                news_summary=test_art.summary,
                news_published_utc=test_pub,
                news_source=test_art.source_name,
                market_question=test_mkt.question,
                market_description=test_mkt.description,
                yes_price=test_mkt.yes_price,
                no_price=test_mkt.no_price,
                stage1=s1,
            )
            print(
                f"      Stage 2 (Google Search Grounding) OK: model={s2.usage.model_name} "
                f"latency={s2.usage.latency_ms}ms tok={s2.usage.tokens_in}/{s2.usage.tokens_out} "
                f"cost=${s2.usage.est_cost_usd:.5f} grounding_urls={len(s2.grounding_urls)}\n"
                f"      -> approve={s2.approve} adj_prob={s2.adjusted_prob:.2f} flags={s2.risk_flags}\n"
                f"      -> skeptic_note_ru: {s2.skeptic_note_ru}"
            )
            if s2.grounding_urls:
                print(f"      -> sample grounding URL: {s2.grounding_urls[0][:100]}")
            print("=== DRY-RUN COMPLETE ===")
        finally:
            await self.close_clients()


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main() -> None:
    parser = argparse.ArgumentParser(description="Polymarket News Sniper Bot (Paper Mode)")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--dry-run", action="store_true", help="Run 1 live index + RSS + Vertex AI dry-run cycle")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    _setup_logging(verbose=args.verbose)
    cfg = load_config(args.config)
    feeds = load_feeds(cfg.feeds_path)
    bot = PolyNewsBot(cfg, feeds)

    if args.dry_run:
        asyncio.run(bot.run_dry_run())
        return

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, bot.request_stop)
            except NotImplementedError:
                pass
        await bot.run_forever()

    try:
        asyncio.run(_runner())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
