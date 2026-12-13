from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bot_poly_news import PolyNewsBot
from src.config import BotConfig, ExecutionConfig, FeedSource, KillSwitchConfig, VertexConfig
from src.db import NewsDB
from src.feeds import NewsArticle, compute_article_hash, compute_title_hash, is_article_fresh, parse_feed_bytes
from src.indexer import MarketIndex
from src.orderbook import (
    get_best_ask,
    get_best_bid,
    get_mid_price,
    inspect_book_depth,
    parse_levels,
    simulate_buy_vwap,
    simulate_sell_bids_vwap,
)
from src.polymarket_api import (
    ActiveMarket,
    evaluate_market_horizon,
    parse_active_market,
    parse_market_resolution,
    should_exclude_market,
)
from src.sizing import evaluate_news_entry, evaluate_take_profit
from src.telegram_bot import TelegramNewsBot, calc_win_potential
from src.vertex_ai import (
    LLMUsage,
    Stage1Verdict,
    Stage2Verdict,
    normalize_pem_private_key,
    get_blocking_skeptic_flags,
    parse_stage1_response,
    parse_stage2_response,
)


def _sample_market(
    cid: str = "0xcond1",
    question: str = "Will the Fed cut interest rates by 25 bps after the January 2027 FOMC meeting?",
    description: str = "This market resolves YES if the Federal Reserve officially cuts the federal funds target range by 25 bps.",
    yes_price: float = 0.45,
    end_date: str | None = None,
) -> ActiveMarket:
    resolved_end_date = (
        (datetime.now(timezone.utc) + timedelta(days=14)).strftime("%Y-%m-%dT23:59:59Z")
        if end_date is None
        else end_date
    )
    return ActiveMarket(
        condition_id=cid,
        market_id="101",
        slug="fed-cut-25bps-jan-2027",
        event_slug="fed-jan-2027",
        event_title="Fed Interest Rate Decision January 2027",
        question=question,
        description=description,
        yes_token_id=f"tok_yes_{cid}",
        no_token_id=f"tok_no_{cid}",
        yes_price=yes_price,
        no_price=round(1.0 - yes_price, 4),
        liquidity_usd=150000.0,
        volume_usd=1200000.0,
        end_date=resolved_end_date,
    )


class TestMarketFilteringAndMatcher(unittest.TestCase):
    def test_excludes_sports_weather_and_crypto_scalping(self) -> None:
        sports_raw = {
            "active": True,
            "closed": False,
            "slug": "nba-lal-bos-2026-12-11",
            "question": "Lakers vs. Celtics",
            "sportsMarketType": "moneyline",
            "outcomes": '["Lakers", "Celtics"]',
            "outcomePrices": '["0.55", "0.45"]',
            "clobTokenIds": '["1", "2"]',
            "liquidityNum": 50000,
            "volumeNum": 200000,
        }
        weather_raw = {
            "active": True,
            "closed": False,
            "slug": "highest-temperature-in-nyc-on-december-12-2026",
            "question": "Highest temperature in NYC on December 12?",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.30", "0.70"]',
            "clobTokenIds": '["1", "2"]',
            "liquidityNum": 15000,
            "volumeNum": 50000,
        }
        scalp_raw = {
            "active": True,
            "closed": False,
            "slug": "btc-up-or-down-15m-2026-12-11",
            "question": "Bitcoin Up or Down - 15 minute?",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.50", "0.50"]',
            "clobTokenIds": '["1", "2"]',
            "liquidityNum": 25000,
            "volumeNum": 100000,
        }
        good_raw = {
            "active": True,
            "closed": False,
            "conditionId": "0xabc",
            "id": "99",
            "slug": "government-shutdown-by-december-12",
            "question": "Government shutdown by December 12?",
            "description": "Resolves YES if the US federal government shuts down before Dec 12.",
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["0.22", "0.78"]',
            "clobTokenIds": '["t1", "t2"]',
            "liquidityNum": 72000,
            "volumeNum": 780000,
        }
        self.assertTrue(should_exclude_market(sports_raw)[0])
        self.assertTrue(should_exclude_market(weather_raw)[0])
        self.assertTrue(should_exclude_market(scalp_raw)[0])
        self.assertIsNone(parse_active_market(sports_raw))
        self.assertIsNone(parse_active_market(weather_raw))
        self.assertIsNone(parse_active_market(scalp_raw))

        parsed = parse_active_market(good_raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.condition_id, "0xabc")
        self.assertAlmostEqual(parsed.yes_price, 0.22)

    def test_lexical_matcher_rare_entities_and_noise_rejection(self) -> None:
        m_fed = _sample_market()
        m_shutdown = _sample_market(
            cid="0xcond2",
            question="Will there be a US Government Shutdown before December 15?",
            description="Resolves YES if Congress fails to pass a funding bill resulting in a federal government shutdown.",
            yes_price=0.20,
        )
        m_sec = _sample_market(
            cid="0xcond3",
            question="Will the SEC approve a Solana Spot ETF in 2026?",
            description="Resolves YES if the U.S. Securities and Exchange Commission approves a spot Solana ETF.",
            yes_price=0.40,
        )

        idx = MarketIndex()
        idx.rebuild([m_fed, m_shutdown, m_sec])
        self.assertEqual(idx.size, 3)

        # Positive match using alias expansion (Federal Reserve + FOMC + interest rates + bps)
        hits_fed = idx.match_article(
            title="Federal Reserve cuts interest rates by 25 bps in official FOMC decision",
            summary="The FOMC voted to reduce the benchmark rate by 25 basis points today.",
            min_rare_entity_matches=2,
            min_bm25_score=4.5,
        )
        self.assertTrue(len(hits_fed) >= 1)
        self.assertEqual(hits_fed[0].market.condition_id, "0xcond1")
        self.assertGreaterEqual(len(hits_fed[0].rare_entity_hits), 2)

        # Positive match for SEC + Solana + Spot ETF
        hits_sec = idx.match_article(
            title="SEC officially approves first Solana Spot ETF for trading",
            summary="The Securities and Exchange Commission signed off on Solana spot ETF filings.",
            min_rare_entity_matches=2,
            min_bm25_score=4.5,
        )
        self.assertTrue(len(hits_sec) >= 1)
        self.assertEqual(hits_sec[0].market.condition_id, "0xcond3")

        # Noise rejection: irrelevant lifestyle/boilerplate article must NOT trigger LLM
        hits_noise = idx.match_article(
            title="Market consensus says official December announcement could change things next year",
            summary="Breaking report from credible sources about global companies.",
            min_rare_entity_matches=2,
            min_bm25_score=4.5,
        )
        self.assertEqual(hits_noise, [])


class TestVertexParsers(unittest.TestCase):
    def test_stage1_parser_fenced_json_and_clamping(self) -> None:
        raw = """Here is the verdict:
        ```json
        {
          "event_type": "CONFIRMED_RESOLUTION",
          "affected_side": "YES",
          "estimated_prob": 97,
          "confidence": 0.94,
          "rule_check": "Официальный релиз ФРС напрямую выполняет критерий.",
          "summary_ru": "ФРС официально снизила ставку на 25 б.п."
        }
        ```"""
        usage = LLMUsage(model_name="gemini-3-flash-preview", tokens_in=300, tokens_out=90, est_cost_usd=0.0001, latency_ms=1450)
        v = parse_stage1_response(raw, usage)
        self.assertEqual(v.event_type, "CONFIRMED_RESOLUTION")
        self.assertEqual(v.affected_side, "YES")
        self.assertAlmostEqual(v.estimated_prob, 0.97)
        self.assertAlmostEqual(v.confidence, 0.94)
        self.assertIn("ФРС", v.summary_ru)

    def test_stage1_invalid_enum_falls_back_safely(self) -> None:
        raw = json.dumps({
            "event_type": "MAYBE_HYPE",
            "affected_side": "BOTH",
            "estimated_prob": 1.5,
            "confidence": -0.2,
            "rule_check": "",
            "summary_ru": "Шум",
        })
        v = parse_stage1_response(raw, LLMUsage(model_name="m"))
        self.assertEqual(v.event_type, "IRRELEVANT")
        self.assertEqual(v.affected_side, "NONE")
        self.assertEqual(v.confidence, 0.0)

    def test_stage2_parser_merges_grounding_urls(self) -> None:
        raw = json.dumps({
            "approve": True,
            "adjusted_prob": 0.94,
            "risk_flags": ["minor_timing_delay"],
            "grounding_urls": ["https://www.federalreserve.gov/newsevents/pressreleases/monetary20261211a.htm"],
            "skeptic_note_ru": "Подтверждено официальным релизом ФРС, опровержений нет.",
        })
        gm = {
            "groundingChunks": [
                {"web": {"uri": "https://www.reuters.com/markets/fed-decision"}},
                {"web": {"uri": "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261211a.htm"}},
            ]
        }
        v = parse_stage2_response(raw, gm, LLMUsage(model_name="gemini-3-flash-preview", used_grounding=True))
        self.assertTrue(v.approve)
        self.assertAlmostEqual(v.adjusted_prob, 0.94)
        self.assertEqual(len(v.grounding_urls), 2)
        self.assertIn("https://www.reuters.com/markets/fed-decision", v.grounding_urls)

    def test_pem_normalization(self) -> None:
        mangled = "-----BEGIN PRIVATE KEY----- ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmnopqrstuvwxyz0123456789 -----END PRIVATE KEY-----"
        pem = normalize_pem_private_key(mangled).decode("ascii")
        self.assertTrue(pem.startswith("-----BEGIN PRIVATE KEY-----\n"))
        self.assertTrue(pem.endswith("\n-----END PRIVATE KEY-----\n"))


class TestOrderbookSizingAndTakeProfit(unittest.TestCase):
    def test_clob_sorting_and_depth_within_3c(self) -> None:
        # Mimic Polymarket CLOB raw ordering: asks DESCENDING, bids ASCENDING
        book = {
            "asks": [
                {"price": "0.95", "size": "500"},
                {"price": "0.56", "size": "100"},  # outside best_ask + 0.03 (0.50 + 0.03 = 0.53)
                {"price": "0.52", "size": "40"},   # inside +3c -> $20.80
                {"price": "0.50", "size": "40"},   # best ask -> $20.00
            ],
            "bids": [
                {"price": "0.10", "size": "1000"},
                {"price": "0.45", "size": "100"},
                {"price": "0.47", "size": "80"},   # best bid
            ],
        }
        asks = parse_levels(book["asks"], ascending=True)
        bids = parse_levels(book["bids"], ascending=False)
        self.assertEqual(asks[0].price, 0.50)
        self.assertEqual(bids[0].price, 0.47)
        self.assertAlmostEqual(get_best_ask(book) or 0, 0.50)
        self.assertAlmostEqual(get_best_bid(book) or 0, 0.47)
        self.assertAlmostEqual(get_mid_price(book, 0.0), 0.485)

        depth = inspect_book_depth(book, max_ask_slippage_abs=0.03)
        self.assertAlmostEqual(depth.spread or 0, 0.03)
        # Depth within 0.50..0.53 = 0.50*40 + 0.52*40 = 40.80
        self.assertAlmostEqual(depth.depth_within_cap_usd, 40.80, places=2)

        # Auto-sizing caps Kelly ($60) down to available depth ($40.80)
        cfg = ExecutionConfig()
        ev = evaluate_news_entry(
            book,
            event_type="STRONG_CATALYST",
            adjusted_prob=0.80,
            current_equity_usd=2000.0,
            cash_usd=2000.0,
            current_total_exposure_usd=0.0,
            cfg=cfg,
        )
        self.assertTrue(ev.eligible)
        self.assertEqual(ev.action, "BUY")
        self.assertAlmostEqual(ev.size_usd, 40.80, places=2)
        assert ev.vwap is not None and ev.effective_price is not None
        self.assertAlmostEqual(ev.effective_price, ev.vwap * 1.0125, places=6)

    def test_spread_liquidity_and_event_type_thresholds(self) -> None:
        cfg = ExecutionConfig()

        # Wide spread ($0.08 > $0.06) -> SKIP_SPREAD
        wide_book = {
            "asks": [{"price": "0.60", "size": "200"}],
            "bids": [{"price": "0.52", "size": "200"}],
        }
        ev_sp = evaluate_news_entry(
            wide_book,
            event_type="STRONG_CATALYST",
            adjusted_prob=0.82,
            current_equity_usd=2000.0,
            cash_usd=2000.0,
            current_total_exposure_usd=0.0,
            cfg=cfg,
        )
        self.assertFalse(ev_sp.eligible)
        self.assertEqual(ev_sp.action, "SKIP_SPREAD")

        # Shallow depth within +3c ($10 < $15) -> SKIP_LIQUIDITY
        thin_book = {
            "asks": [{"price": "0.90", "size": "500"}, {"price": "0.50", "size": "20"}],
            "bids": [{"price": "0.48", "size": "200"}],
        }
        ev_liq = evaluate_news_entry(
            thin_book,
            event_type="STRONG_CATALYST",
            adjusted_prob=0.80,
            current_equity_usd=2000.0,
            cash_usd=2000.0,
            current_total_exposure_usd=0.0,
            cfg=cfg,
        )
        self.assertFalse(ev_liq.eligible)
        self.assertEqual(ev_liq.action, "SKIP_LIQUIDITY")

        # CONFIRMED_RESOLUTION: vwap 0.88, prob 0.96 -> eff 0.891, edge 0.069 >= 0.05 -> BUY!
        conf_book = {
            "asks": [{"price": "0.88", "size": "200"}],
            "bids": [{"price": "0.86", "size": "200"}],
        }
        ev_conf = evaluate_news_entry(
            conf_book,
            event_type="CONFIRMED_RESOLUTION",
            adjusted_prob=0.96,
            current_equity_usd=2000.0,
            cash_usd=2000.0,
            current_total_exposure_usd=0.0,
            cfg=cfg,
        )
        self.assertTrue(ev_conf.eligible)
        self.assertEqual(ev_conf.action, "BUY")

        # CONFIRMED_RESOLUTION with vwap=0.91 (> 0.90) -> SKIP_EDGE
        high_conf_book = {
            "asks": [{"price": "0.91", "size": "200"}],
            "bids": [{"price": "0.89", "size": "200"}],
        }
        ev_conf_hi = evaluate_news_entry(
            high_conf_book,
            event_type="CONFIRMED_RESOLUTION",
            adjusted_prob=0.99,
            current_equity_usd=2000.0,
            cash_usd=2000.0,
            current_total_exposure_usd=0.0,
            cfg=cfg,
        )
        self.assertFalse(ev_conf_hi.eligible)
        self.assertEqual(ev_conf_hi.action, "SKIP_EDGE")

    def test_smart_take_profit_logic(self) -> None:
        cfg = ExecutionConfig()
        # Bought 100 shares at cost $50 (vwap ~0.494). adjusted_prob = 0.75 -> target bid >= 0.72.
        # Raw bids ascending (CLOB format): best bid is 0.73 (60 shares) + 0.71 (60 shares) -> sell 100 shares:
        # gross = 60*0.73 + 40*0.71 = 43.8 + 28.4 = 72.20; fee 1.25% = 0.9025; net = 71.2975 -> profit = +42.6% >= 20%
        book_tp = {
            "bids": [
                {"price": "0.60", "size": "200"},
                {"price": "0.71", "size": "60"},
                {"price": "0.73", "size": "60"},
            ],
            "asks": [{"price": "0.75", "size": "100"}],
        }
        # 1. STRONG_CATALYST -> triggers TP!
        tp = evaluate_take_profit(
            book_tp,
            event_type="STRONG_CATALYST",
            adjusted_prob=0.75,
            shares=100.0,
            cost_usd=50.0,
            cfg=cfg,
        )
        self.assertTrue(tp.should_exit)
        self.assertAlmostEqual(tp.sell_vwap or 0, 0.722, places=4)
        self.assertAlmostEqual(tp.net_proceeds_usd, 72.20 * (1.0 - 0.0125), places=4)
        self.assertGreater(tp.net_profit_pct, 0.40)

        # 2. CONFIRMED_RESOLUTION -> NEVER triggers TP (holds to $1.00)
        tp_conf = evaluate_take_profit(
            book_tp,
            event_type="CONFIRMED_RESOLUTION",
            adjusted_prob=0.75,
            shares=100.0,
            cost_usd=50.0,
            cfg=cfg,
        )
        self.assertFalse(tp_conf.should_exit)

        # 3. STRONG_CATALYST when best_bid meets target (0.72) but profit < 20% (cost=$65 -> net=$71.30 -> +9.7%) -> NO TP
        tp_low_prof = evaluate_take_profit(
            book_tp,
            event_type="STRONG_CATALYST",
            adjusted_prob=0.75,
            shares=100.0,
            cost_usd=65.0,
            cfg=cfg,
        )
        self.assertFalse(tp_low_prof.should_exit)
        self.assertIn("profit_below_20pct", tp_low_prof.reason)

    def test_gamma_resolution_parser(self) -> None:
        m_yes_won = {"closed": True, "outcomes": '["Yes", "No"]', "outcomePrices": '["1", "0"]'}
        m_no_won = {"closed": True, "outcomes": '["Yes", "No"]', "outcomePrices": '["0", "1"]'}
        m_open = {"closed": False, "outcomes": '["Yes", "No"]', "outcomePrices": '["1", "0"]'}
        m_unsettled = {"closed": True, "outcomes": '["Yes", "No"]', "outcomePrices": '["0.94", "0.06"]'}

        self.assertEqual(parse_market_resolution(m_yes_won, "YES"), 1.0)
        self.assertEqual(parse_market_resolution(m_yes_won, "NO"), 0.0)
        self.assertEqual(parse_market_resolution(m_no_won, "NO"), 1.0)
        self.assertIsNone(parse_market_resolution(m_open, "YES"))
        self.assertIsNone(parse_market_resolution(m_unsettled, "YES"))


class TestFeedsDedupAndAge(unittest.TestCase):
    def test_rss_parsing_dedup_and_90m_age(self) -> None:
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Test Feed</title>
        <item>
          <title>Fed cuts rates by 25 bps</title>
          <link>https://example.com/fed-cut?utm_source=rss&amp;utm_medium=feed</link>
          <guid>guid-1</guid>
          <description>&lt;p&gt;Official FOMC announcement.&lt;/p&gt;</description>
          <pubDate>Fri, 11 Dec 2026 17:30:00 GMT</pubDate>
        </item>
        </channel></rss>"""
        src = FeedSource(id="test", name="Test", category="finance", url="https://example.com/rss")
        arts = parse_feed_bytes(rss_xml, src)
        self.assertEqual(len(arts), 1)
        a = arts[0]
        # Tracking params stripped -> same article_hash as clean URL
        clean_hash = compute_article_hash("https://example.com/fed-cut", "guid-1", a.title)
        self.assertEqual(a.article_hash, clean_hash)
        self.assertEqual(a.title_hash, compute_title_hash("FED cuts rates by 25 bps!"))
        self.assertEqual(a.summary, "Official FOMC announcement.")

        # Fresh at 18:30 (60m old <= 90m), stale at 19:15 (105m old > 90m)
        self.assertTrue(is_article_fresh(a, now_utc=datetime(2026, 12, 11, 18, 30, tzinfo=timezone.utc), max_age_minutes=90))
        self.assertFalse(is_article_fresh(a, now_utc=datetime(2026, 12, 11, 19, 15, tzinfo=timezone.utc), max_age_minutes=90))

        # Undated articles must be rejected as non-fresh
        undated = NewsArticle(
            article_hash="u1",
            title_hash="ut1",
            url="https://example.com/archive",
            guid="u1",
            source_id="test",
            source_name="Test",
            category="finance",
            tier=2,
            title="Evergreen recap",
            summary="Old recap",
            published_at=None,
        )
        self.assertFalse(is_article_fresh(undated, now_utc=datetime(2026, 12, 11, 18, 30, tzinfo=timezone.utc), max_age_minutes=90))


class _FakeVertex:
    def __init__(self, s1: Stage1Verdict, s2: Stage2Verdict) -> None:
        self.s1 = s1
        self.s2 = s2
        self.s1_calls = 0
        self.s2_calls = 0

    async def verify_stage1(self, **_kwargs: Any) -> Stage1Verdict:
        self.s1_calls += 1
        return self.s1

    async def verify_stage2_skeptic(self, **_kwargs: Any) -> Stage2Verdict:
        self.s2_calls += 1
        return self.s2


class _FakePoly:
    def __init__(self, book: dict[str, Any], closed_map: dict[str, dict[str, Any]] | None = None) -> None:
        self.book = book
        self.closed_map = closed_map or {}

    async def get_orderbook(self, _token_id: str) -> dict[str, Any]:
        return self.book

    async def fetch_closed_markets_by_condition_ids(self, _cids: list[str]) -> dict[str, dict[str, Any]]:
        return self.closed_map


class TestBotEndToEndKillSwitchAndLLMLimit(unittest.IsolatedAsyncioTestCase):
    async def _make_bot(self, tmpdir: str, max_llm_calls: int = 200) -> PolyNewsBot:
        cfg = BotConfig(
            bot_id="poly_news",
            initial_balance_usd=2000.0,
            db_path=str(Path(tmpdir) / "sim_news.db"),
            vertex=VertexConfig(max_llm_calls_per_day=max_llm_calls),
            execution=ExecutionConfig(execution_delay_seconds=0.0),
            kill_switch=KillSwitchConfig(
                max_daily_realized_loss_usd=100.0,
                max_realized_drawdown_pct=0.15,
                max_consecutive_api_errors=5,
            ),
        )
        bot = PolyNewsBot(cfg, feeds=[])
        await bot.db.connect()
        await bot.db.init_bot_state(cfg.bot_id, cfg.initial_balance_usd, day_key=bot._local_day_key())
        return bot

    async def test_two_stage_pipeline_buy_and_daily_llm_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp, max_llm_calls=2)
            try:
                mkt = _sample_market(cid="0xtest1", yes_price=0.50)
                bot.index.rebuild([mkt])
                art = NewsArticle(
                    article_hash="h1",
                    title_hash="th1",
                    url="https://www.federalreserve.gov/release1",
                    guid="g1",
                    source_id="fed",
                    source_name="Federal Reserve",
                    category="finance",
                    tier=1,
                    title="Federal Reserve cuts interest rates by 25 bps after FOMC meeting",
                    summary="Official FOMC statement confirms 25 bps cut.",
                    published_at=datetime.now(timezone.utc),
                )
                matches = bot.index.match_article(title=art.title, summary=art.summary)
                self.assertEqual(len(matches), 1)

                s1 = Stage1Verdict(
                    event_type="CONFIRMED_RESOLUTION",
                    affected_side="YES",
                    estimated_prob=0.96,
                    confidence=0.95,
                    rule_check="Официальный релиз ФРС",
                    summary_ru="ФРС снизила ставку на 25 б.п.",
                    usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=200, tokens_out=80, est_cost_usd=0.0001, latency_ms=1500),
                )
                s2 = Stage2Verdict(
                    approve=True,
                    adjusted_prob=0.95,
                    risk_flags=[],
                    grounding_urls=["https://www.federalreserve.gov/release1"],
                    skeptic_note_ru="Подтверждено в Google Search.",
                    usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=300, tokens_out=100, est_cost_usd=0.0351, latency_ms=4200, used_grounding=True),
                )
                bot.vertex = _FakeVertex(s1, s2)  # type: ignore[assignment]
                bot.poly = _FakePoly(
                    book={
                        "asks": [{"price": "0.80", "size": "200"}],
                        "bids": [{"price": "0.78", "size": "200"}],
                    }
                )  # type: ignore[assignment]

                action = await bot.process_candidate_match(art, matches[0])
                self.assertEqual(action, "BUY")
                self.assertEqual(bot.vertex.s1_calls, 1)  # type: ignore[attr-defined]
                self.assertEqual(bot.vertex.s2_calls, 1)  # type: ignore[attr-defined]

                open_pos = await bot.db.get_open_positions("poly_news")
                self.assertEqual(len(open_pos), 1)
                self.assertEqual(open_pos[0]["event_type"], "CONFIRMED_RESOLUTION")

                # Because max_llm_calls_per_day=2 and Stage1+Stage2 used 2 calls, Kill-Switch must now pause bot!
                st = await bot.db.get_bot_state("poly_news")
                assert st is not None
                self.assertEqual(int(st["llm_calls_today"]), 2)
                self.assertEqual(int(st["is_active"]), 0)
                self.assertIn("LLM_DAILY_LIMIT", str(st["pause_reason"]))

                # Attempting another candidate while paused must make ZERO LLM calls
                mkt2 = _sample_market(cid="0xtest2", yes_price=0.40)
                bot.index.rebuild([mkt2])
                m2 = bot.index.match_article(title=art.title, summary=art.summary)
                act2 = await bot.process_candidate_match(art, m2[0])
                self.assertIsNone(act2)
                self.assertEqual(bot.vertex.s1_calls, 1)  # type: ignore[attr-defined]
            finally:
                await bot.db.close()

    async def test_realized_kill_switch_ignores_open_spread_but_trips_on_realized_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp, max_llm_calls=200)
            try:
                # Open a $60 position
                await bot.db.open_position_and_log_buy(
                    bot_id="poly_news",
                    condition_id="0xks1",
                    event_slug="ks1",
                    question="Test market 1",
                    side="YES",
                    token_id="tok1",
                    event_type="STRONG_CATALYST",
                    news_title="Headline",
                    news_url="https://example.com",
                    news_source="Test",
                    stage1_prob=0.80,
                    stage1_confidence=0.90,
                    adjusted_prob=0.80,
                    entry_vwap=0.50,
                    effective_price=0.50625,
                    net_edge=0.29375,
                    shares=118.5,
                    cost_usd=60.0,
                    fee_usd=0.74,
                    summary_ru="s1",
                    rule_check="ok",
                    skeptic_note_ru="s2",
                    risk_flags=[],
                    grounding_urls=[],
                    model_name="gemini-3-flash-preview",
                    tokens_in=100,
                    tokens_out=50,
                    est_cost_usd=0.001,
                    latency_ms=1500,
                )
                # Even if live CLOB bid crashes to $0.01 (huge unrealized bid-ask spread), Kill-Switch MUST NOT trip!
                bot.poly = _FakePoly(
                    book={"bids": [{"price": "0.01", "size": "500"}], "asks": [{"price": "0.99", "size": "500"}]}
                )  # type: ignore[assignment]
                ks_reason = await bot.evaluate_kill_switch()
                self.assertIsNone(ks_reason)

                # Now simulate 2 realized losing resolutions totaling -$120 (<= -$100 daily realized loss limit)
                await bot.db.open_position_and_log_buy(
                    bot_id="poly_news",
                    condition_id="0xks2",
                    event_slug="ks2",
                    question="Test market 2",
                    side="YES",
                    token_id="tok2",
                    event_type="STRONG_CATALYST",
                    news_title="Headline 2",
                    news_url="https://example.com/2",
                    news_source="Test",
                    stage1_prob=0.80,
                    stage1_confidence=0.90,
                    adjusted_prob=0.80,
                    entry_vwap=0.50,
                    effective_price=0.50625,
                    net_edge=0.29375,
                    shares=118.5,
                    cost_usd=60.0,
                    fee_usd=0.74,
                    summary_ru="s1",
                    rule_check="ok",
                    skeptic_note_ru="s2",
                    risk_flags=[],
                    grounding_urls=[],
                    model_name="gemini-3-flash-preview",
                    tokens_in=100,
                    tokens_out=50,
                    est_cost_usd=0.001,
                    latency_ms=1500,
                )
                bot.poly = _FakePoly(
                    book={"bids": [], "asks": []},
                    closed_map={
                        "0xks1": {"closed": True, "outcomes": '["Yes", "No"]', "outcomePrices": '["0", "1"]'},
                        "0xks2": {"closed": True, "outcomes": '["Yes", "No"]', "outcomePrices": '["0", "1"]'},
                    },
                )  # type: ignore[assignment]

                exits = await bot.check_exits()
                self.assertEqual(exits["resolved"], 2)

                st = await bot.db.get_bot_state("poly_news")
                assert st is not None
                self.assertEqual(int(st["is_active"]), 0)
                self.assertIn("DAILY_REALIZED_LOSS", str(st["pause_reason"]))
            finally:
                await bot.db.close()

    async def test_consecutive_api_errors_kill_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp)
            try:
                bot._consecutive_api_errors = 5
                reason = await bot.evaluate_kill_switch()
                self.assertIsNotNone(reason)
                assert reason is not None
                self.assertIn("CONSECUTIVE_API_ERRORS", reason)
            finally:
                await bot.db.close()

    async def test_stage1_rejection_skips_stage2_and_sets_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp)
            try:
                mkt = _sample_market(cid="0xs1rej", yes_price=0.50)
                bot.index.rebuild([mkt])
                art = NewsArticle(
                    article_hash="hr1",
                    title_hash="thr1",
                    url="https://example.com/rumor",
                    guid="gr1",
                    source_id="src",
                    source_name="TestNews",
                    category="finance",
                    tier=2,
                    title="Federal Reserve interest rates FOMC rumor circulates",
                    summary="Anonymous speculation about FOMC bps decision.",
                    published_at=datetime.now(timezone.utc),
                )
                matches = bot.index.match_article(title=art.title, summary=art.summary)
                s1 = Stage1Verdict(
                    event_type="RUMOR_OR_OPINION",
                    affected_side="YES",
                    estimated_prob=0.55,
                    confidence=0.60,
                    rule_check="Только слух",
                    summary_ru="Неподтверждённый слух.",
                    usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=150, tokens_out=50, latency_ms=1100),
                )
                s2 = Stage2Verdict(
                    approve=True, adjusted_prob=0.9, risk_flags=[], grounding_urls=[], skeptic_note_ru="",
                    usage=LLMUsage(model_name="gemini-3-flash-preview"),
                )
                bot.vertex = _FakeVertex(s1, s2)  # type: ignore[assignment]
                act = await bot.process_candidate_match(art, matches[0])
                self.assertEqual(act, "SKIP_LLM_FILTER")
                self.assertEqual(bot.vertex.s1_calls, 1)  # type: ignore[attr-defined]
                self.assertEqual(bot.vertex.s2_calls, 0)  # type: ignore[attr-defined]

                # Second attempt within 45-min cooldown must be skipped with 0 extra LLM calls
                act_cd = await bot.process_candidate_match(art, matches[0])
                self.assertIsNone(act_cd)
                self.assertEqual(bot.vertex.s1_calls, 1)  # type: ignore[attr-defined]
            finally:
                await bot.db.close()

    async def test_stage2_rejection_logs_skip_skeptic_and_shows_in_last(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp)
            try:
                mkt = _sample_market(cid="0xs2rej", yes_price=0.40)
                bot.index.rebuild([mkt])
                art = NewsArticle(
                    article_hash="hr2",
                    title_hash="thr2",
                    url="https://example.com/fed2",
                    guid="gr2",
                    source_id="src",
                    source_name="TestNews",
                    category="finance",
                    tier=2,
                    title="Federal Reserve interest rates cut 25 bps after FOMC",
                    summary="Headline claims FOMC cut.",
                    published_at=datetime.now(timezone.utc),
                )
                matches = bot.index.match_article(title=art.title, summary=art.summary)
                s1 = Stage1Verdict(
                    event_type="STRONG_CATALYST",
                    affected_side="YES",
                    estimated_prob=0.75,
                    confidence=0.88,
                    rule_check="Предварительно ок",
                    summary_ru="Сильный катализатор.",
                    usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=150, tokens_out=60, latency_ms=1300),
                )
                s2 = Stage2Verdict(
                    approve=False,
                    adjusted_prob=0.42,
                    risk_flags=["retracted_report"],
                    grounding_urls=["https://example.com/denial"],
                    skeptic_note_ru="Опровергнуто в свежих сообщениях.",
                    usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=250, tokens_out=80, latency_ms=4100, used_grounding=True),
                )
                bot.vertex = _FakeVertex(s1, s2)  # type: ignore[assignment]
                act = await bot.process_candidate_match(art, matches[0])
                self.assertEqual(act, "SKIP_SKEPTIC")
                self.assertEqual(len(await bot.db.get_open_positions("poly_news")), 0)

                last_rows = await bot.db.get_last_llm_signals("poly_news", limit=5)
                self.assertEqual(len(last_rows), 1)
                self.assertEqual(last_rows[0]["action"], "SKIP_SKEPTIC")
            finally:
                await bot.db.close()

    async def test_take_profit_end_to_end_and_drawdown_kill_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp)
            try:
                # Open STRONG_CATALYST position: cost $50, 100 shares, adjusted_prob=0.75
                await bot.db.open_position_and_log_buy(
                    bot_id="poly_news",
                    condition_id="0xtp1",
                    event_slug="tp1",
                    question="Catalyst market TP",
                    side="YES",
                    token_id="tok_tp1",
                    event_type="STRONG_CATALYST",
                    news_title="Big Catalyst",
                    news_url="https://example.com/tp",
                    news_source="CNBC",
                    stage1_prob=0.76,
                    stage1_confidence=0.90,
                    adjusted_prob=0.75,
                    entry_vwap=0.494,
                    effective_price=0.50,
                    net_edge=0.25,
                    shares=100.0,
                    cost_usd=50.0,
                    fee_usd=0.62,
                    summary_ru="Катализатор",
                    rule_check="ok",
                    skeptic_note_ru="ok",
                    risk_flags=[],
                    grounding_urls=[],
                    model_name="gemini-3-flash-preview",
                    tokens_in=100,
                    tokens_out=50,
                    est_cost_usd=0.035,
                    latency_ms=3000,
                )
                bot.poly = _FakePoly(
                    book={"bids": [{"price": "0.73", "size": "150"}], "asks": [{"price": "0.75", "size": "100"}]},
                    closed_map={},
                )  # type: ignore[assignment]
                exits = await bot.check_exits()
                self.assertEqual(exits["take_profit"], 1)
                self.assertEqual(len(await bot.db.get_open_positions("poly_news")), 0)

                stats = await bot.db.get_stats("poly_news")
                self.assertEqual(stats["tp_closes"], 1)
                self.assertEqual(stats["total_wins"], 1)
                self.assertGreater(stats["total_realized_pnl_usd"], 20.0)

                # Test -15% realized drawdown Kill-Switch (peak $2022 -> cash drops to $1690 -> -16.4%)
                await bot.db.conn.execute(
                    "UPDATE bots_state SET cash_usd = 1690.0, daily_start_equity_usd = 1700.0 WHERE bot_id = 'poly_news'"
                )
                await bot.db.conn.commit()
                reason = await bot.evaluate_kill_switch()
                self.assertIsNotNone(reason)
                assert reason is not None
                self.assertIn("REALIZED_DRAWDOWN", reason)
            finally:
                await bot.db.close()

    async def test_day_rollover_resets_llm_counter_and_resumes_llm_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp, max_llm_calls=200)
            try:
                await bot.db.record_llm_usage("poly_news", calls=200, tokens_in=50000, tokens_out=15000, est_cost_usd=1.5)
                await bot.db.set_bot_active("poly_news", False, pause_reason="LLM_DAILY_LIMIT (200/200)")
                rolled = await bot.db.ensure_day_rollover("poly_news", "2099-01-01", 2000.0)
                self.assertTrue(rolled)
                st = await bot.db.get_bot_state("poly_news")
                assert st is not None
                self.assertEqual(int(st["llm_calls_today"]), 0)
                self.assertEqual(int(st["is_active"]), 1)
                self.assertIsNone(st["pause_reason"])
            finally:
                await bot.db.close()


class TestTelegramFormattingAndSerialization(unittest.IsolatedAsyncioTestCase):
    def test_win_potential_and_buy_message_format(self) -> None:
        book = {"asks": [{"price": "0.45", "size": "500"}], "bids": [{"price": "0.43", "size": "500"}]}
        walk = simulate_buy_vwap(book, size_usd=60.0, fee_rate=0.0125, max_ask_slippage_abs=0.03)
        self.assertTrue(walk.ok)

        pot = calc_win_potential(shares=walk.shares, cost_usd=walk.size_usd)
        self.assertAlmostEqual(pot.payout_usd, walk.shares, places=6)
        self.assertAlmostEqual(pot.net_profit_usd, walk.shares - 60.0, places=6)
        self.assertAlmostEqual(pot.roi_pct, ((walk.shares - 60.0) / 60.0) * 100.0, places=4)
        self.assertEqual(calc_win_potential(10.0, 0.0).roi_pct, 0.0)

        msg = TelegramNewsBot.format_buy_message(
            question="Will the Fed cut interest rates by 25 bps?",
            side="YES",
            event_type="CONFIRMED_RESOLUTION",
            news_source="Reuters",
            news_title="Fed cuts rates by 25 bps",
            news_url="https://reuters.com/fed-cut",
            summary_ru="ФРС официально снизила ставку на 25 б.п.",
            rule_check="Совпадает с критерием резолюции.",
            skeptic_note_ru="Подтверждено официальным релизом.",
            grounding_urls=["https://federalreserve.gov/release"],
            adjusted_prob=0.95,
            vwap=walk.vwap or 0.45,
            effective_price=walk.effective_price or 0.455625,
            spread=0.02,
            net_edge=0.494,
            size_usd=walk.size_usd,
            shares=walk.shares,
            fee_usd=walk.fee_usd,
            cash_after=1940.0,
            total_latency_ms=4200,
            execution_delay_s=5.0,
        )
        self.assertIn("https://reuters.com/fed-cut", msg)
        self.assertIn("<b>Вердикт Stage 1:</b> ФРС официально снизила ставку на 25 б.п.", msg)
        self.assertIn("<b>Скептик (Search Grounding, 1 ист.):</b> Подтверждено официальным релизом.", msg)
        self.assertIn("<b>Чистый edge:</b> <b>+49.4%</b>", msg)
        self.assertIn("<b>Вход:</b> $60.00 (131.69 долей, ком. $0.74)", msg)
        expected_win = "💰 <b>При победе:</b> выручка $131.69 | чистая прибыль <b>+$71.69 (+119.5%)</b>"
        self.assertIn(expected_win, msg)
        self.assertLess(msg.index("<b>Вход:</b>"), msg.index(expected_win))
        self.assertLess(msg.index(expected_win), msg.index("<b>Задержка реакции:</b>"))

    async def test_positions_formatting_and_portfolio_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BotConfig(
                bot_id="poly_news",
                db_path=str(Path(tmp) / "sim_news.db"),
                telegram_bot_token="",
                telegram_chat_id="",
            )
            bot = PolyNewsBot(cfg, feeds=[])
            await bot.db.connect()
            await bot.db.init_bot_state("poly_news", 2000.0, day_key="2026-12-12")

            class _FakePolyBook:
                async def get_orderbook(self, _tid: str) -> dict[str, list[dict[str, str]]]:
                    return {"bids": [{"price": "0.50", "size": "200"}], "asks": [{"price": "0.52", "size": "200"}]}

            bot.poly = _FakePolyBook()  # type: ignore[assignment]
            try:
                empty = await bot._cmd_positions("")
                self.assertIn("нет", empty)
                self.assertNotIn("Итого по открытым позициям", empty)

                await bot.db.open_position_and_log_buy(
                    bot_id="poly_news",
                    condition_id="0xc1",
                    event_slug="ev1",
                    question="Fed cuts 25 bps?",
                    side="YES",
                    token_id="tok1",
                    event_type="CONFIRMED_RESOLUTION",
                    news_title="Fed official release",
                    news_url="https://example.com/1",
                    news_source="Reuters",
                    stage1_prob=0.96,
                    stage1_confidence=0.95,
                    adjusted_prob=0.95,
                    entry_vwap=0.45,
                    effective_price=0.455625,
                    net_edge=0.494,
                    shares=60.0 / (0.45 * 1.0125),
                    cost_usd=60.0,
                    fee_usd=0.74,
                    summary_ru="ok",
                    rule_check="ok",
                    skeptic_note_ru="ok",
                    risk_flags=[],
                    grounding_urls=[],
                    model_name="gemini-3-flash-preview",
                    tokens_in=100,
                    tokens_out=50,
                    est_cost_usd=0.01,
                    latency_ms=1000,
                )
                await bot.db.open_position_and_log_buy(
                    bot_id="poly_news",
                    condition_id="0xc2",
                    event_slug="ev2",
                    question="SEC approves Solana ETF?",
                    side="YES",
                    token_id="tok2",
                    event_type="STRONG_CATALYST",
                    news_title="SEC filing update",
                    news_url="https://example.com/2",
                    news_source="CNBC",
                    stage1_prob=0.80,
                    stage1_confidence=0.90,
                    adjusted_prob=0.78,
                    entry_vwap=0.4938,
                    effective_price=0.50,
                    net_edge=0.28,
                    shares=80.0,
                    cost_usd=40.0,
                    fee_usd=0.49,
                    summary_ru="ok",
                    rule_check="ok",
                    skeptic_note_ru="ok",
                    risk_flags=[],
                    grounding_urls=[],
                    model_name="gemini-3-flash-preview",
                    tokens_in=100,
                    tokens_out=50,
                    est_cost_usd=0.01,
                    latency_ms=1000,
                )

                pos_txt = await bot._cmd_positions("")
                self.assertIn("При победе: выручка $131.69 (чистыми <b>+$71.69 / +119.5%</b>)", pos_txt)
                self.assertIn("При победе: выручка $80.00 (чистыми <b>+$40.00 / +100.0%</b>)", pos_txt)
                self.assertIn(
                    "суммарно вложено $100.00 → максимальная выручка $211.69 (чистыми <b>+$111.69 / +111.7%</b>)",
                    pos_txt,
                )
            finally:
                await bot.db.close()

    async def test_send_message_strictly_sequential(self) -> None:
        tg = TelegramNewsBot("dummy_token", "12345")
        in_flight = 0
        max_in_flight = 0
        delivered: list[str] = []

        class _FakeResp:
            status_code = 200
            text = "ok"

        class _FakeClient:
            async def post(self, _url: str, json: dict[str, object]) -> _FakeResp:
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                text = str(json["text"])
                if "1,940.00" in text:
                    await asyncio.sleep(0.05)
                delivered.append(text)
                in_flight -= 1
                return _FakeResp()

        tg._client = _FakeClient()  # type: ignore[assignment]
        t1 = asyncio.create_task(tg.send_message("BUY 1 Свободный кэш: $1,940.00"))
        await asyncio.sleep(0.005)
        t2 = asyncio.create_task(tg.send_message("BUY 2 Свободный кэш: $1,880.00"))
        await asyncio.gather(t1, t2)

        self.assertEqual(max_in_flight, 1)
        self.assertEqual(len(delivered), 2)
        self.assertIn("$1,940.00", delivered[0])
        self.assertIn("$1,880.00", delivered[1])


class TestHorizonAndSkepticHardBlocks(unittest.IsolatedAsyncioTestCase):
    async def _make_bot(self, tmpdir: str, max_days: float = 30.0) -> PolyNewsBot:
        cfg = BotConfig(
            bot_id="poly_news",
            initial_balance_usd=2000.0,
            db_path=str(Path(tmpdir) / "sim_news.db"),
            max_days_to_resolution=max_days,
            vertex=VertexConfig(max_llm_calls_per_day=200),
            execution=ExecutionConfig(execution_delay_seconds=0.0),
        )
        bot = PolyNewsBot(cfg, feeds=[])
        await bot.db.connect()
        await bot.db.init_bot_state(cfg.bot_id, cfg.initial_balance_usd, day_key=bot._local_day_key())
        return bot

    def test_evaluate_market_horizon_boundaries(self) -> None:
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        ok_14, d14, _ = evaluate_market_horizon("2026-12-26T12:00:00Z", max_days=30, now_utc=now)
        self.assertTrue(ok_14)
        self.assertAlmostEqual(d14 or 0.0, 14.0, places=1)

        ok_384, d384, reason_384 = evaluate_market_horizon("2027-12-31T23:59:59Z", max_days=30, now_utc=now)
        self.assertFalse(ok_384)
        self.assertGreater(d384 or 0.0, 380.0)
        self.assertIn("days_to_resolution=", reason_384)

        ok_missing, dm, reason_m = evaluate_market_horizon("", max_days=30, now_utc=now)
        self.assertFalse(ok_missing)
        self.assertIsNone(dm)
        self.assertEqual(reason_m, "missing_end_date")

        ok_exp, de, reason_e = evaluate_market_horizon("2026-12-10T00:00:00Z", max_days=30, now_utc=now)
        self.assertFalse(ok_exp)
        self.assertLess(de or 0.0, 0.0)
        self.assertIn("market_expired", reason_e)

    def test_blocking_skeptic_flags_helper(self) -> None:
        self.assertEqual(get_blocking_skeptic_flags(["minor_delay"]), [])
        self.assertEqual(
            get_blocking_skeptic_flags(["STALE_PRICE_POTENTIAL", "LONG_TIMEFRAME_RISK"]),
            ["STALE_PRICE_POTENTIAL", "LONG_TIMEFRAME_RISK"],
        )
        self.assertEqual(
            get_blocking_skeptic_flags(["stale_price_potential: filed 5 days ago"]),
            ["STALE_PRICE_POTENTIAL: FILED 5 DAYS AGO"],
        )

    async def test_horizon_384d_skipped_before_llm_and_14d_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = await self._make_bot(tmp, max_days=30.0)
            try:
                now = datetime.now(timezone.utc)
                long_end = (now + timedelta(days=384)).strftime("%Y-%m-%dT23:59:59Z")
                short_end = (now + timedelta(days=14)).strftime("%Y-%m-%dT23:59:59Z")

                mkt_384 = _sample_market(
                    cid="0xlong384",
                    question="Tesla and SpaceX merger officially announced by December 31, 2027?",
                    description="Resolves YES if Tesla and SpaceX announce a merger before Dec 31, 2027.",
                    yes_price=0.62,
                    end_date=long_end,
                )
                mkt_missing = _sample_market(
                    cid="0xmissing_end",
                    question="Tesla and SpaceX merger announced anytime?",
                    description="No end date set.",
                    yes_price=0.50,
                    end_date="",
                )
                mkt_14 = _sample_market(
                    cid="0xshort14",
                    question="Will the Fed cut interest rates by 25 bps after the upcoming FOMC meeting?",
                    description="Resolves YES if the Federal Reserve cuts rates by 25 bps.",
                    yes_price=0.50,
                    end_date=short_end,
                )

                s1 = Stage1Verdict(
                    event_type="CONFIRMED_RESOLUTION",
                    affected_side="YES",
                    estimated_prob=0.96,
                    confidence=0.95,
                    rule_check="Official release",
                    summary_ru="Подтверждено",
                    usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=200, tokens_out=60, est_cost_usd=0.0001, latency_ms=800),
                )
                s2 = Stage2Verdict(
                    approve=True,
                    adjusted_prob=0.95,
                    risk_flags=[],
                    grounding_urls=["https://example.com/official"],
                    skeptic_note_ru="Ок",
                    usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=250, tokens_out=80, est_cost_usd=0.0351, latency_ms=1200, used_grounding=True),
                )
                fake_vertex = _FakeVertex(s1, s2)
                bot.vertex = fake_vertex  # type: ignore[assignment]
                bot.poly = _FakePoly(
                    book={"asks": [{"price": "0.80", "size": "200"}], "bids": [{"price": "0.78", "size": "200"}]}
                )  # type: ignore[assignment]

                art_tesla = NewsArticle(
                    article_hash="ht1",
                    title_hash="htt1",
                    url="https://example.com/tesla-spacex",
                    guid="gt1",
                    source_id="verge",
                    source_name="The Verge",
                    category="tech",
                    tier=2,
                    title="Why the SpaceX-Tesla merger fell apart",
                    summary="Tesla and SpaceX merger talks collapsed.",
                    published_at=now,
                )
                bot.index.rebuild([mkt_384, mkt_missing])
                m_long = bot.index.match_article(title=art_tesla.title, summary=art_tesla.summary, top_k=2)
                self.assertEqual(len(m_long), 2)

                # Both 384-day and missing-end-date markets must reject as SKIP_HORIZON with ZERO Vertex AI calls
                for m in m_long:
                    act = await bot.process_candidate_match(art_tesla, m)
                    self.assertEqual(act, "SKIP_HORIZON")

                self.assertEqual(fake_vertex.s1_calls, 0)
                self.assertEqual(fake_vertex.s2_calls, 0)
                st = await bot.db.get_bot_state("poly_news")
                assert st is not None
                self.assertEqual(int(st["llm_calls_today"]), 0)

                stats = await bot.db.get_stats("poly_news")
                self.assertEqual(stats["action_counts"].get("SKIP_HORIZON", 0), 2)

                # 14-day market passes horizon check, calls Stage 1 + Stage 2, and executes BUY
                art_fed = NewsArticle(
                    article_hash="hf1",
                    title_hash="hft1",
                    url="https://www.federalreserve.gov/release14",
                    guid="gf1",
                    source_id="fed",
                    source_name="Federal Reserve",
                    category="finance",
                    tier=1,
                    title="Federal Reserve cuts interest rates by 25 bps after FOMC meeting",
                    summary="Official FOMC statement confirms 25 bps cut.",
                    published_at=now,
                )
                bot.index.rebuild([mkt_14])
                m_short = bot.index.match_article(title=art_fed.title, summary=art_fed.summary)
                self.assertEqual(len(m_short), 1)
                act_short = await bot.process_candidate_match(art_fed, m_short[0])
                self.assertEqual(act_short, "BUY")
                self.assertEqual(fake_vertex.s1_calls, 1)
                self.assertEqual(fake_vertex.s2_calls, 1)
            finally:
                await bot.db.close()

    async def test_skeptic_hard_block_on_stale_and_long_timeframe_flags(self) -> None:
        for bad_flags in (
            ["STALE_PRICE_POTENTIAL"],
            ["LONG_TIMEFRAME_RISK"],
            ["STALE_PRICE_POTENTIAL", "LONG_TIMEFRAME_RISK"],
        ):
            with tempfile.TemporaryDirectory() as tmp:
                bot = await self._make_bot(tmp, max_days=30.0)
                try:
                    now = datetime.now(timezone.utc)
                    mkt = _sample_market(
                        cid="0xstale1",
                        yes_price=0.50,
                        end_date=(now + timedelta(days=10)).strftime("%Y-%m-%dT23:59:59Z"),
                    )
                    art = NewsArticle(
                        article_hash="hs1",
                        title_hash="hst1",
                        url="https://example.com/recap",
                        guid="gs1",
                        source_id="verge",
                        source_name="The Verge",
                        category="finance",
                        tier=2,
                        title="Federal Reserve cuts interest rates by 25 bps after FOMC meeting",
                        summary="Recap of FOMC rate cut from last week.",
                        published_at=now,
                    )
                    bot.index.rebuild([mkt])
                    matches = bot.index.match_article(title=art.title, summary=art.summary)
                    self.assertEqual(len(matches), 1)

                    s1 = Stage1Verdict(
                        event_type="STRONG_CATALYST",
                        affected_side="NO",
                        estimated_prob=0.95,
                        confidence=0.95,
                        rule_check="ok",
                        summary_ru="Ретроспективная статья",
                        usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=200, tokens_out=60, est_cost_usd=0.0001, latency_ms=800),
                    )
                    # Even if Stage 2 formally approves with high prob (0.95), hard-block flags MUST trigger SKIP_SKEPTIC!
                    s2 = Stage2Verdict(
                        approve=True,
                        adjusted_prob=0.95,
                        risk_flags=list(bad_flags),
                        grounding_urls=["https://example.com/sec-8k"],
                        skeptic_note_ru="Событие произошло 5 дней назад.",
                        usage=LLMUsage(model_name="gemini-3-flash-preview", tokens_in=250, tokens_out=80, est_cost_usd=0.0351, latency_ms=1200, used_grounding=True),
                    )
                    bot.vertex = _FakeVertex(s1, s2)  # type: ignore[assignment]
                    bot.poly = _FakePoly(
                        book={"asks": [{"price": "0.38", "size": "500"}], "bids": [{"price": "0.36", "size": "500"}]}
                    )  # type: ignore[assignment]

                    act = await bot.process_candidate_match(art, matches[0])
                    self.assertEqual(act, "SKIP_SKEPTIC", f"Expected hard block for {bad_flags}")
                    open_pos = await bot.db.get_open_positions("poly_news")
                    self.assertEqual(open_pos, [])
                    stats = await bot.db.get_stats("poly_news")
                    self.assertEqual(stats["action_counts"].get("SKIP_SKEPTIC", 0), 1)
                    self.assertEqual(stats["action_counts"].get("BUY", 0), 0)
                finally:
                    await bot.db.close()


if __name__ == "__main__":
    unittest.main()
