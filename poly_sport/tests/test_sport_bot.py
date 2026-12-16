from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.config import BotConfig
from src.cross_bot_guard import check_sibling_opposite_position
from src.db import SportDB
from src.devig import american_to_decimal, devig_power
from src.matcher import (
    SharpEvent,
    check_match_timing,
    entities_match,
    match_poly_event_to_sharp,
    normalize_entity_name,
    parse_polymarket_sports_event,
)
from src.odds_client import (
    SharpOddsClient,
    deduplicate_sharp_events,
    parse_matchbook_payload,
    parse_pinnacle_guest_payload,
    parse_ps3838_compact_payload,
    parse_the_odds_api_payload,
)
from src.orderbook import simulate_buy_from_orderbook
from src.sizing import compute_kelly_stake


def test_devig_power_2way_and_3way_exact_sum_and_high_vig_rejection() -> None:
    # 2-way Pinnacle NBA line (~2.4% vig): 1.65 vs 2.38
    res2 = devig_power([1.65, 2.38], max_overround=1.07)
    assert res2.ok is True
    assert sum(res2.fair_probs) == pytest.approx(1.0, abs=1e-9)
    assert res2.fair_probs[0] > res2.fair_probs[1]
    assert 1.01 < res2.overround < 1.04

    # 3-way Pinnacle EPL line (~2.6% vig): Home 1.92, Draw 3.65, Away 4.30
    res3 = devig_power([1.92, 3.65, 4.30], max_overround=1.07)
    assert res3.ok is True
    assert len(res3.fair_probs) == 3
    assert sum(res3.fair_probs) == pytest.approx(1.0, abs=1e-9)
    # Power method penalizes longshots more than multiplicative normalization
    raw_sum = sum(res3.raw_implied)
    mult_longshot = res3.raw_implied[2] / raw_sum
    assert res3.fair_probs[2] < mult_longshot

    # High vig (> 1.07) rejected with SKIP_HIGH_VIG
    high_vig = devig_power([1.80, 1.85], max_overround=1.07)  # overround = 1.096
    assert high_vig.ok is False
    assert high_vig.reason == "SKIP_HIGH_VIG"

    # American -> decimal conversion
    assert american_to_decimal(-150) == pytest.approx(1.6667, abs=1e-4)
    assert american_to_decimal(+140) == pytest.approx(2.40, abs=1e-4)


def test_entity_normalization_aliases_and_category_guards() -> None:
    # NBA aliases
    assert entities_match("LA Lakers", "Los Angeles Lakers", sport="nba")
    assert entities_match("Celtics", "Boston Celtics", sport="nba")
    assert entities_match("OKC", "Oklahoma City Thunder", sport="nba")

    # NHL aliases
    assert entities_match("Maple Leafs", "Toronto Maple Leafs", sport="nhl")
    assert entities_match("Blue Jackets", "Columbus Blue Jackets", sport="nhl")

    # Soccer aliases + sport-specific disambiguation (Spurs)
    assert entities_match("Man City", "Manchester City FC", sport="soccer")
    assert entities_match("Spurs", "Tottenham Hotspur", sport="soccer")
    assert entities_match("Spurs", "San Antonio Spurs", sport="nba")
    assert not entities_match("Spurs", "Tottenham Hotspur", sport="nba")

    # CS2 / Esports aliases
    assert entities_match("NaVi", "Natus Vincere", sport="cs2")
    assert entities_match("G2", "G2 Esports", sport="cs2")

    # Individual sports (Tennis / UFC): surname + first initial OK, distinct first names rejected
    assert entities_match("C. Alcaraz", "Carlos Alcaraz", sport="tennis")
    assert entities_match("I. Makhachev", "Islam Makhachev", sport="ufc")
    assert not entities_match("Venus Williams", "Serena Williams", sport="tennis")
    assert not entities_match("Venus Williams", "Victoria Williams", sport="tennis")

    # Gender / youth mismatch strictly rejected!
    assert not entities_match("Arsenal Women", "Arsenal", sport="soccer")
    assert not entities_match("Manchester City U21", "Manchester City", sport="soccer")
    assert normalize_entity_name("Real Madrid CF", sport="soccer") == "real madrid"


def test_parse_polymarket_2way_3way_and_reject_ambiguous() -> None:
    # 1. Clean 2-way NBA moneyline event (real Polymarket Gamma structure)
    nba_event = {
        "id": "ev_nba_1",
        "slug": "nba-celtics-vs-nets",
        "title": "Celtics vs. Nets",
        "markets": [
            {
                "conditionId": "0xspread",
                "question": "Celtics (-6.5) vs. Nets",
                "outcomes": json.dumps(["Celtics", "Nets"]),
                "clobTokenIds": json.dumps(["tok_sp1", "tok_sp2"]),
                "gameStartTime": "2026-12-14 20:00:00+00",
                "active": True,
                "closed": False,
            },
            {
                "conditionId": "0xml_nba",
                "question": "Celtics vs. Nets",
                "outcomes": json.dumps(["Celtics", "Nets"]),
                "clobTokenIds": json.dumps(["tok_bos", "tok_bkn"]),
                "gameStartTime": "2026-12-14 20:00:00+00",
                "endDate": "2026-12-14T20:00:00Z",
                "active": True,
                "closed": False,
            },
        ],
    }
    parsed_nba = parse_polymarket_sports_event(nba_event, sport_hint="nba")
    assert parsed_nba.ok is True
    assert parsed_nba.is_three_way is False
    assert len(parsed_nba.legs) == 2
    assert parsed_nba.legs[0].token_id == "tok_bos"
    assert parsed_nba.legs[1].token_id == "tok_bkn"

    # 2. Clean 3-way Soccer event
    epl_event = {
        "id": "ev_epl_1",
        "slug": "epl-man-city-vs-arsenal",
        "title": "Man City vs. Arsenal",
        "gameStartTime": "2026-12-15 16:30:00+00",
        "markets": [
            {
                "conditionId": "0xc_mc",
                "question": "Will Man City win on 2026-12-15?",
                "outcomes": ["Yes", "No"],
                "clobTokenIds": ["tok_mc_yes", "tok_mc_no"],
                "gameStartTime": "2026-12-15 16:30:00+00",
                "active": True,
                "closed": False,
            },
            {
                "conditionId": "0xc_draw",
                "question": "Will Man City vs. Arsenal end in a draw?",
                "outcomes": ["Yes", "No"],
                "clobTokenIds": ["tok_draw_yes", "tok_draw_no"],
                "gameStartTime": "2026-12-15 16:30:00+00",
                "active": True,
                "closed": False,
            },
            {
                "conditionId": "0xc_ars",
                "question": "Will Arsenal win on 2026-12-15?",
                "outcomes": ["Yes", "No"],
                "clobTokenIds": ["tok_ars_yes", "tok_ars_no"],
                "gameStartTime": "2026-12-15 16:30:00+00",
                "active": True,
                "closed": False,
            },
        ],
    }
    parsed_epl = parse_polymarket_sports_event(epl_event, sport_hint="soccer")
    assert parsed_epl.ok is True
    assert parsed_epl.is_three_way is True
    # 3 YES legs + 3 NO complement legs = 6 total legs
    assert len(parsed_epl.legs) == 6
    yes_legs = [lg for lg in parsed_epl.legs if not lg.is_complement]
    no_legs = [lg for lg in parsed_epl.legs if lg.is_complement]
    assert len(yes_legs) == 3
    assert len(no_legs) == 3
    assert {lg.token_id for lg in no_legs} == {"tok_mc_no", "tok_draw_no", "tok_ars_no"}

    # 3. Disqualified markets (Map 1, Halftime, Spread, Futures) -> SKIP_MATCH_AMBIGUOUS
    for bad_title in (
        "Counter-Strike: G2 vs NAVI - Map 1 Winner",
        "Arsenal vs Chelsea - Halftime Result",
        "NBA: 2027 Champion",
        "Lakers vs Heat O/U 221.5",
    ):
        bad_ev = {"id": "bad", "title": bad_title, "markets": [{"conditionId": "0x1", "question": bad_title, "outcomes": ["A", "B"], "clobTokenIds": ["1", "2"]}]}
        res = parse_polymarket_sports_event(bad_ev)
        assert res.ok is False
        assert res.reason == "SKIP_MATCH_AMBIGUOUS"


def test_matching_timing_and_ambiguity_guards() -> None:
    now = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
    # Pre-match timing: < 15m -> SKIP_LIVE_MATCH, > 72h -> SKIP_HORIZON
    assert check_match_timing(now + timedelta(minutes=10), now) == (False, "SKIP_LIVE_MATCH")
    assert check_match_timing(now - timedelta(minutes=5), now) == (False, "SKIP_LIVE_MATCH")
    assert check_match_timing(now + timedelta(hours=75), now) == (False, "SKIP_HORIZON")
    assert check_match_timing(now + timedelta(hours=4), now) == (True, "ok")

    # Match with swapped home/away order + within 6h tolerance
    poly_ev = parse_polymarket_sports_event(
        {
            "id": "ev1",
            "title": "LA Lakers vs. Celtics",
            "markets": [
                {
                    "conditionId": "0xcond_lal",
                    "question": "LA Lakers vs. Celtics",
                    "outcomes": ["LA Lakers", "Celtics"],
                    "clobTokenIds": ["tok_lal", "tok_bos"],
                    "gameStartTime": "2026-12-14 01:00:00+00",
                    "active": True,
                    "closed": False,
                }
            ],
        },
        sport_hint="nba",
    )
    sharp_ok = SharpEvent(
        event_id="pin:1",
        sport="nba",
        league="NBA",
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        start_time_utc=datetime(2026, 12, 14, 1, 30, tzinfo=timezone.utc),
        bookmaker="pinnacle",
        odds_home=1.55,
        odds_away=2.55,
        is_three_way=False,
    )
    mapping = match_poly_event_to_sharp(poly_ev, [sharp_ok], time_tolerance_hours=6.0)
    assert mapping.ok is True
    # Swapped: tok_bos -> home(0), tok_lal -> away(1)
    assert mapping.leg_to_sharp_index["tok_bos"] == 0
    assert mapping.leg_to_sharp_index["tok_lal"] == 1

    # Time drift > 6h rejected
    sharp_far = SharpEvent(
        event_id="pin:2",
        sport="nba",
        league="NBA",
        home_team="Boston Celtics",
        away_team="Los Angeles Lakers",
        start_time_utc=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
        bookmaker="pinnacle",
        odds_home=1.55,
        odds_away=2.55,
        is_three_way=False,
    )
    assert match_poly_event_to_sharp(poly_ev, [sharp_far], time_tolerance_hours=6.0).ok is False

    # Multiple matching sharp events -> SKIP_MATCH_AMBIGUOUS
    dup = match_poly_event_to_sharp(poly_ev, [sharp_ok, sharp_ok], time_tolerance_hours=6.0)
    assert dup.ok is False
    assert dup.reason == "SKIP_MATCH_AMBIGUOUS"


def test_orderbook_sizing_and_odds_parsers() -> None:
    book = {
        "bids": [{"price": "0.52", "size": "400"}],
        "asks": [{"price": "0.54", "size": "400"}, {"price": "0.55", "size": "300"}],
    }
    sim = simulate_buy_from_orderbook(book, notional_usd=45.0)
    assert sim.ok is True
    assert sim.spread == pytest.approx(0.02, abs=1e-6)
    # Real CLOB V3 sports fee: p + 0.05 * p * (1 - p) = 0.54 + 0.01242 = 0.55242
    assert sim.effective_price == pytest.approx(0.54 + 0.05 * 0.54 * 0.46, abs=1e-5)
    assert sim.fee_usd == pytest.approx(sim.shares * (0.05 * 0.54 * 0.46), abs=1e-4)

    # Wide spread (> 0.04) -> SKIP_SPREAD
    wide_book = {"bids": [{"price": "0.40", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]}
    assert simulate_buy_from_orderbook(wide_book, notional_usd=45.0).reason == "SKIP_SPREAD"

    # Low liquidity (< $150) -> SKIP_LIQUIDITY
    thin_book = {"bids": [{"price": "0.52", "size": "50"}], "asks": [{"price": "0.54", "size": "50"}]}
    assert simulate_buy_from_orderbook(thin_book, notional_usd=45.0).reason == "SKIP_LIQUIDITY"

    # Kelly sizing capped at $45
    sz = compute_kelly_stake(
        fair_prob=0.68,
        effective_price=0.55,
        cash_usd=2000.0,
        current_open_cost_usd=0.0,
        equity_usd=2000.0,
        kelly_fraction=0.25,
        min_trade_usd=10.0,
        max_trade_usd=45.0,
        max_total_exposure_pct=0.50,
    )
    assert sz.ok is True
    assert sz.stake_usd == 45.0

    # Parse Pinnacle Guest & The Odds API payloads cleanly
    pin_evs = parse_pinnacle_guest_payload(
        "nba",
        [{"id": 101, "type": "matchup", "isLive": False, "startTime": "2026-12-14T20:00:00Z", "league": {"name": "NBA"}, "participants": [{"alignment": "home", "name": "Boston Celtics"}, {"alignment": "away", "name": "Brooklyn Nets"}]}],
        [{"matchupId": 101, "type": "moneyline", "period": 0, "isAlternate": False, "prices": [{"designation": "home", "price": -200}, {"designation": "away", "price": 170}]}],
    )
    assert len(pin_evs) == 1
    assert pin_evs[0].odds_home == pytest.approx(1.5, abs=1e-4)
    assert pin_evs[0].odds_away == pytest.approx(2.7, abs=1e-4)

    oa_evs = parse_the_odds_api_payload(
        "soccer",
        "soccer_epl",
        [
            {
                "id": "oa1",
                "sport_title": "EPL",
                "home_team": "Manchester City",
                "away_team": "Arsenal",
                "commence_time": "2026-12-15T16:30:00Z",
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Manchester City", "price": 1.95},
                                    {"name": "Draw", "price": 3.60},
                                    {"name": "Arsenal", "price": 4.10},
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    )
    assert len(oa_evs) == 1
    assert oa_evs[0].is_three_way is True
    assert oa_evs[0].odds_draw == 3.60


def test_cross_bot_opposite_guard_allows_same_token_blocks_opposite(tmp_path: Path) -> None:
    copy_db = tmp_path / "sim_bots.db"
    conn = sqlite3.connect(copy_db)
    conn.executescript(
        """
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT, condition_id TEXT, token_id TEXT, outcome TEXT, status TEXT
        );
        INSERT INTO positions (bot_id, condition_id, token_id, outcome, status)
        VALUES ('poly_copy', '0xmatch1', 'tok_celtics', 'Celtics', 'OPEN');
        INSERT INTO positions (bot_id, condition_id, token_id, outcome, status)
        VALUES ('poly_copy', '0xmatch_closed', 'tok_old', 'Heat', 'CLOSED');
        """
    )
    conn.commit()
    conn.close()

    # Same condition_id + SAME token_id -> ALLOWED
    same = check_sibling_opposite_position(str(copy_db), "poly_copy", "0xmatch1", "tok_celtics")
    assert same.blocked is False

    # Same condition_id + DIFFERENT token_id -> HARD BLOCK (SKIP_CROSS_BOT_OPPOSITE)
    opp = check_sibling_opposite_position(str(copy_db), "poly_copy", "0xmatch1", "tok_nets")
    assert opp.blocked is True
    assert opp.conflicting_bot == "poly_copy"
    assert opp.existing_outcome == "Celtics"
    assert "poly_copy" in opp.note

    # Closed sibling position does NOT block
    closed = check_sibling_opposite_position(str(copy_db), "poly_copy", "0xmatch_closed", "tok_other")
    assert closed.blocked is False


@pytest.mark.asyncio
async def test_db_open_resolve_and_accounting_invariant(tmp_path: Path) -> None:
    db = SportDB(tmp_path / "sim_sport.db")
    await db.connect(initial_balance_usd=2000.0)
    try:
        pos_id = await db.open_position(
            condition_id="0xc1",
            event_slug="nba-celtics-vs-nets",
            question="Celtics vs. Nets",
            sport="nba",
            league="NBA",
            match_title="Celtics vs. Nets",
            home_team="Boston Celtics",
            away_team="Brooklyn Nets",
            start_time_utc="2026-12-14T20:00:00Z",
            outcome="Celtics",
            token_id="tok_bos",
            odds_provider="pinnacle_guest",
            sharp_book="pinnacle",
            sharp_decimal_odds=1.50,
            overround=1.024,
            fair_prob=0.65,
            entry_vwap=0.55,
            effective_price=0.5569,
            edge_at_entry=0.0931,
            shares=80.8045,
            cost_usd=45.0,
            fee_usd=0.56,
            note="test_buy",
        )
        assert pos_id == 1
        assert await db.verify_accounting() is True
        st = await db.get_state()
        assert st.cash_usd == pytest.approx(1955.0, abs=1e-4)

        open_list = await db.get_open_positions()
        assert len(open_list) == 1
        payout, pnl = await db.resolve_position(open_list[0], payout_per_share=1.0, source="clob")
        assert payout == pytest.approx(80.8045, abs=1e-3)
        assert pnl == pytest.approx(35.8045, abs=1e-3)
        assert await db.verify_accounting() is True
        st2 = await db.get_state()
        assert st2.cash_usd == pytest.approx(2035.8045, abs=1e-3)
        assert await db.get_meta("accounting_ok") == "1"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_bot_scan_cycle_standby_and_cross_bot_opposite_block(tmp_path: Path) -> None:
    from bot_poly_sport import SportValueBot
    from src.odds_client import OddsFetchReport

    # Prepare sibling poly_copy DB with OPEN position on Nets (tok_bkn) for 0xcond_celtics
    copy_db = tmp_path / "sim_bots.db"
    conn = sqlite3.connect(copy_db)
    conn.executescript(
        """
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT, condition_id TEXT, token_id TEXT, outcome TEXT, status TEXT
        );
        INSERT INTO positions (bot_id, condition_id, token_id, outcome, status)
        VALUES ('poly_copy', '0xcond_celtics', 'tok_bkn', 'Nets', 'OPEN');
        """
    )
    conn.commit()
    conn.close()

    future_start = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S+00")
    fake_poly_ev = (
        "nba",
        {
            "id": "ev_celtics",
            "slug": "nba-celtics-vs-nets",
            "title": "Celtics vs. Nets",
            "markets": [
                {
                    "conditionId": "0xcond_celtics",
                    "question": "Celtics vs. Nets",
                    "outcomes": ["Celtics", "Nets"],
                    "clobTokenIds": ["tok_bos", "tok_bkn"],
                    "gameStartTime": future_start,
                    "endDate": future_start,
                    "active": True,
                    "closed": False,
                }
            ],
        },
    )

    cfg = BotConfig(
        db_path=str(tmp_path / "sim_sport.db"),
        sibling_copy_db_path=str(copy_db),
        sports=["nba"],
    )
    bot = SportValueBot(cfg)
    await bot.db.connect(initial_balance_usd=2000.0)
    try:
        async def _mock_poly_events(*args, **kwargs):
            return [fake_poly_ev]

        async def _mock_book(token_id: str):
            # Make Celtics cheap (0.50 vs fair ~0.68 -> +17% edge!)
            if token_id == "tok_bos":
                return {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]}
            return {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]}

        bot.poly_client.fetch_upcoming_sports_events = _mock_poly_events  # type: ignore[method-assign]
        bot.poly_client.fetch_orderbook = _mock_book  # type: ignore[method-assign]

        # 1. Standby mode when Pinnacle returns 403 -> ZERO fake odds, ZERO trades
        async def _mock_blocked(*args, **kwargs):
            return OddsFetchReport(
                ok=False,
                provider_used="pinnacle_guest",
                status="pinnacle_blocked_403_awaiting_key",
                events=[],
                error_detail="HTTP 403 Cloudflare",
            )

        bot.odds_client.fetch_sharp_events = _mock_blocked  # type: ignore[method-assign]
        sum_standby = await bot.run_scan_cycle()
        assert sum_standby["mode"] == "standby_awaiting_sharp_odds"
        assert sum_standby["trades_opened"] == 0
        assert sum_standby["poly_matches_parsed"] == 1

        # 2. Live sharp line favors Celtics (tok_bos), but poly_copy holds Nets (tok_bkn) -> SKIP_CROSS_BOT_OPPOSITE
        sharp_dt = datetime.now(timezone.utc) + timedelta(hours=8)

        async def _mock_sharp_ok(*args, **kwargs):
            return OddsFetchReport(
                ok=True,
                provider_used="the_odds_api",
                status="ok",
                events=[
                    SharpEvent(
                        event_id="oa:1",
                        sport="nba",
                        league="NBA",
                        home_team="Boston Celtics",
                        away_team="Brooklyn Nets",
                        start_time_utc=sharp_dt,
                        bookmaker="pinnacle",
                        odds_home=1.45,
                        odds_away=2.85,
                        is_three_way=False,
                    )
                ],
            )

        bot.odds_client.fetch_sharp_events = _mock_sharp_ok  # type: ignore[method-assign]
        sum_blocked = await bot.run_scan_cycle()
        assert sum_blocked["trades_opened"] == 0
        assert sum_blocked["skip_counts"].get("SKIP_CROSS_BOT_OPPOSITE") == 1
        stats = await bot.db.get_stats_summary()
        assert stats.get("SKIP_CROSS_BOT_OPPOSITE") == 1

        # 3. Switch sibling poly_copy position to SAME side (tok_bos) -> ALLOWED and BUY opens!
        c2 = sqlite3.connect(copy_db)
        c2.execute("UPDATE positions SET token_id = 'tok_bos', outcome = 'Celtics' WHERE condition_id = '0xcond_celtics'")
        c2.commit()
        c2.close()

        sum_allowed = await bot.run_scan_cycle()
        assert sum_allowed["trades_opened"] == 1
        assert len(await bot.db.get_open_positions()) == 1
        assert await bot.db.verify_accounting() is True
    finally:
        await bot.odds_client.aclose()
        await bot.poly_client.aclose()
        await bot.tg.aclose()
        await bot.db.close()


def test_parse_ps3838_compact_payload_2way_and_3way_odds_order() -> None:
    """Verify PS3838 et={awayTeam:0, homeTeam:1, draw:2} alignment and live-section exclusion."""
    # Soccer 3-way: Hull City (home) underdog 4.65, Tottenham Hotspur (away) favorite 1.862, Draw 3.60
    soccer_payload = {
        "l": [
            [
                29,
                "Soccer",
                [
                    [
                        1980,
                        "England - Premier League",
                        [
                            [
                                9999999,
                                "Live Home",
                                "Live Away",
                                1,
                                1797278400000,
                                0,
                                1,
                                0,
                                {"0": [[], [], ["1.500", "2.600", "3.200", 1, 0, 1000.0, 0]]},
                            ]
                        ],
                    ]
                ],
            ]
        ],
        "n": [
            [
                29,
                "Soccer",
                [
                    [
                        1980,
                        "England - Premier League",
                        [
                            [
                                1641396117,
                                "Hull City",
                                "Tottenham Hotspur",
                                9,
                                1797278400000,
                                0,
                                1,
                                46,
                                {"0": [[], [], ["1.862", "4.650", "3.600", 3838444546, 0, 20000.0, 0]]},
                            ]
                        ],
                    ]
                ],
            ]
        ],
    }
    soccer_evs = parse_ps3838_compact_payload("soccer", soccer_payload)
    assert len(soccer_evs) == 1  # live event excluded!
    ev = soccer_evs[0]
    assert ev.event_id == "ps3838:1641396117"
    assert ev.bookmaker == "pinnacle_ps3838"
    assert ev.home_team == "Hull City"
    assert ev.away_team == "Tottenham Hotspur"
    assert ev.odds_home == pytest.approx(4.650)
    assert ev.odds_away == pytest.approx(1.862)
    assert ev.odds_draw == pytest.approx(3.600)
    assert ev.is_three_way is True

    # Tennis 2-way: Lisa Pigato (home, favorite 1.414) vs Aneta Laboutkova (away, underdog 2.970)
    tennis_payload = {
        "n": [
            [
                33,
                "Tennis",
                [
                    [
                        302984,
                        "WTA 125k Limoges - R1",
                        [
                            [
                                1642197679,
                                "Lisa Pigato",
                                "Aneta Laboutkova",
                                2,
                                1797265800000,
                                0,
                                1,
                                0,
                                {"0": [[], [], ["2.970", "1.414", None, 3838440175, 0, 1750.0, 1]]},
                            ]
                        ],
                    ]
                ],
            ]
        ]
    }
    tennis_evs = parse_ps3838_compact_payload("tennis", tennis_payload)
    assert len(tennis_evs) == 1
    tev = tennis_evs[0]
    assert tev.home_team == "Lisa Pigato"
    assert tev.away_team == "Aneta Laboutkova"
    assert tev.odds_home == pytest.approx(1.414)
    assert tev.odds_away == pytest.approx(2.970)
    assert tev.odds_draw is None
    assert tev.is_three_way is False


def test_parse_matchbook_payload_liquidity_and_dedup_priority() -> None:
    """Matchbook parses liquid pre-match NBA/NHL, rejects wide/live books, and defers to PS3838 on overlap."""
    mb_payload = {
        "total": 2,
        "events": [
            {
                "id": 35124953397100002,
                "name": "Brooklyn Nets at Detroit Pistons",
                "start": "2026-12-15T00:00:00.000Z",
                "status": "open",
                "in-running-flag": False,
                "meta-tags": [{"type": "COMPETITION", "name": "NBA"}],
                "markets": [
                    {
                        "market-type": "money_line",
                        "status": "open",
                        "runners": [
                            {
                                "name": "Brooklyn Nets",
                                "status": "open",
                                "prices": [
                                    {"side": "back", "decimal-odds": 3.80, "available-amount": 85.0},
                                    {"side": "lay", "decimal-odds": 4.10, "available-amount": 65.0},
                                ],
                            },
                            {
                                "name": "Detroit Pistons",
                                "status": "open",
                                "prices": [
                                    {"side": "back", "decimal-odds": 1.33, "available-amount": 400.0},
                                    {"side": "lay", "decimal-odds": 1.36, "available-amount": 370.0},
                                ],
                            },
                        ],
                    }
                ],
            },
            # Illiquid wide spread event -> must be rejected
            {
                "id": 999,
                "name": "Thin Team A at Thin Team B",
                "start": "2026-12-15T00:00:00.000Z",
                "status": "open",
                "in-running-flag": False,
                "meta-tags": [{"type": "COMPETITION", "name": "NBA"}],
                "markets": [
                    {
                        "market-type": "money_line",
                        "status": "open",
                        "runners": [
                            {
                                "name": "Thin Team A",
                                "status": "open",
                                "prices": [
                                    {"side": "back", "decimal-odds": 2.00, "available-amount": 100.0},
                                    {"side": "lay", "decimal-odds": 4.00, "available-amount": 100.0},
                                ],
                            },
                            {
                                "name": "Thin Team B",
                                "status": "open",
                                "prices": [
                                    {"side": "back", "decimal-odds": 2.00, "available-amount": 100.0},
                                    {"side": "lay", "decimal-odds": 2.10, "available-amount": 100.0},
                                ],
                            },
                        ],
                    }
                ],
            },
        ],
    }
    mb_evs = parse_matchbook_payload("nba", mb_payload)
    assert len(mb_evs) == 1
    ev = mb_evs[0]
    assert ev.home_team == "Detroit Pistons"
    assert ev.away_team == "Brooklyn Nets"
    assert ev.odds_home == pytest.approx(1.33)
    assert ev.odds_away == pytest.approx(3.80)
    assert ev.bookmaker == "matchbook"

    # Dedup: PS3838 primary event wins over Matchbook duplicate on same match
    ps_same = SharpEvent(
        event_id="ps3838:1",
        sport="nba",
        league="NBA",
        home_team="Detroit Pistons",
        away_team="Brooklyn Nets",
        start_time_utc=ev.start_time_utc,
        bookmaker="pinnacle_ps3838",
        odds_home=1.34,
        odds_away=3.85,
        is_three_way=False,
    )
    merged = deduplicate_sharp_events([ps_same], mb_evs)
    assert len(merged) == 1
    assert merged[0].bookmaker == "pinnacle_ps3838"


@pytest.mark.asyncio
async def test_sharp_odds_client_arcadia_503_maintenance_failover_and_cooldown() -> None:
    """When Pinnacle Arcadia returns 503 MAINTENANCE, client aborts early, sets cooldown, and fails over."""
    import httpx

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "config/app.json" in url:
            return httpx.Response(200, json={"api": {"haywire": {"apiKey": "test-public-key"}}})
        if "guest.api.arcadia.pinnacle.com" in url:
            return httpx.Response(
                503,
                json={
                    "type": "about:blank",
                    "title": "MAINTENANCE",
                    "detail": "API is currently undergoing maintenance, try again later",
                    "status": 503,
                },
            )
        if "ps3838.com" in url:
            if "sp=29" in url:
                return httpx.Response(
                    200,
                    json={
                        "n": [
                            [
                                29,
                                "Soccer",
                                [
                                    [
                                        1980,
                                        "England - Premier League",
                                        [
                                            [
                                                1641396117,
                                                "Hull City",
                                                "Tottenham Hotspur",
                                                9,
                                                1797278400000,
                                                0,
                                                1,
                                                46,
                                                {"0": [[], [], ["1.862", "4.650", "3.600", 1, 0, 1000.0, 0]]},
                                            ]
                                        ],
                                    ]
                                ],
                            ]
                        ]
                    },
                )
            return httpx.Response(200, json={"n": []})
        if "api.matchbook.com" in url:
            if "sport-ids=4" in url:
                return httpx.Response(
                    200,
                    json={
                        "total": 1,
                        "events": [
                            {
                                "id": 12345,
                                "name": "Brooklyn Nets at Detroit Pistons",
                                "start": "2026-12-15T00:00:00.000Z",
                                "status": "open",
                                "in-running-flag": False,
                                "meta-tags": [{"type": "COMPETITION", "name": "NBA"}],
                                "markets": [
                                    {
                                        "market-type": "money_line",
                                        "status": "open",
                                        "runners": [
                                            {
                                                "name": "Brooklyn Nets",
                                                "status": "open",
                                                "prices": [
                                                    {"side": "back", "decimal-odds": 3.80, "available-amount": 85.0},
                                                    {"side": "lay", "decimal-odds": 4.10, "available-amount": 65.0},
                                                ],
                                            },
                                            {
                                                "name": "Detroit Pistons",
                                                "status": "open",
                                                "prices": [
                                                    {"side": "back", "decimal-odds": 1.33, "available-amount": 400.0},
                                                    {"side": "lay", "decimal-odds": 1.36, "available-amount": 370.0},
                                                ],
                                            },
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"total": 0, "events": []})
        return httpx.Response(404)

    client = SharpOddsClient(provider="pinnacle_guest", request_delay_seconds=0.0)
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        report = await client.fetch_sharp_events(["nba", "soccer"], force_refresh=True)
        assert report.ok is True
        assert report.status == "ok"
        assert report.provider_used == "pinnacle_ps3838+matchbook"
        assert len(report.events) == 2
        # Arcadia was probed ONLY ONCE (aborted immediately on 503 MAINTENANCE, not hammered!)
        arcadia_hits = [u for u in calls if "guest.api.arcadia.pinnacle.com" in u]
        assert len(arcadia_hits) == 1
        assert client._arcadia_maintenance_until > 0.0
    finally:
        await client.aclose()


def test_sport_v3_fees_and_matchbook_mid_devig() -> None:
    from src.devig import devig_matchbook_mid
    from src.odds_client import parse_matchbook_payload
    from src.orderbook import calc_sport_fee_per_share

    # 1) Exact Polymarket CLOB V3 sports fee curve: 0.05 * p * (1 - p) per share
    assert calc_sport_fee_per_share(0.50, rate=0.05, exponent=1.0) == pytest.approx(0.0125, abs=1e-9)
    assert calc_sport_fee_per_share(0.70, rate=0.05, exponent=1.0) == pytest.approx(0.0105, abs=1e-9)
    assert calc_sport_fee_per_share(0.25, rate=0.05, exponent=1.0) == pytest.approx(0.009375, abs=1e-9)

    book_50 = {
        "bids": [{"price": "0.49", "size": "500"}],
        "asks": [{"price": "0.50", "size": "500"}],
    }
    sim_v3 = simulate_buy_from_orderbook(book_50, notional_usd=45.0, fee_schedule_rate=0.05, fee_schedule_exponent=1.0)
    assert sim_v3.ok
    assert sim_v3.effective_price == pytest.approx(0.5125, abs=1e-6)
    assert sim_v3.shares == pytest.approx(45.0 / 0.5125, abs=1e-4)
    assert sim_v3.fee_usd == pytest.approx(sim_v3.shares * 0.0125, abs=1e-4)
    assert sim_v3.shares * sim_v3.vwap_price + sim_v3.fee_usd == pytest.approx(45.0, abs=1e-4)

    # 2) Matchbook parser retains BOTH back and lay odds and devig_matchbook_mid uses mid(back, lay)
    mb_payload = {
        "events": [
            {
                "id": 777,
                "name": "Arsenal vs Chelsea",
                "start": "2026-12-20T15:00:00.000Z",
                "status": "open",
                "in-running-flag": False,
                "meta-tags": [{"type": "COMPETITION", "name": "EPL"}],
                "markets": [
                    {
                        "market-type": "one_x_two",
                        "status": "open",
                        "runners": [
                            {
                                "name": "Arsenal",
                                "status": "open",
                                "prices": [
                                    {"side": "back", "decimal-odds": 2.00, "available-amount": 500.0},
                                    {"side": "lay", "decimal-odds": 2.10, "available-amount": 500.0},
                                ],
                            },
                            {
                                "name": "Draw",
                                "status": "open",
                                "prices": [
                                    {"side": "back", "decimal-odds": 3.50, "available-amount": 300.0},
                                    {"side": "lay", "decimal-odds": 3.60, "available-amount": 300.0},
                                ],
                            },
                            {
                                "name": "Chelsea",
                                "status": "open",
                                "prices": [
                                    {"side": "back", "decimal-odds": 4.20, "available-amount": 300.0},
                                    {"side": "lay", "decimal-odds": 4.40, "available-amount": 300.0},
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
    }
    mb_evs = parse_matchbook_payload("soccer", mb_payload)
    assert len(mb_evs) == 1
    ev = mb_evs[0]
    assert ev.odds_home == pytest.approx(2.00)
    assert ev.lay_odds_home == pytest.approx(2.10)
    assert ev.odds_draw == pytest.approx(3.50)
    assert ev.lay_odds_draw == pytest.approx(3.60)
    assert ev.odds_away == pytest.approx(4.20)
    assert ev.lay_odds_away == pytest.approx(4.40)

    dv = devig_matchbook_mid(
        [ev.odds_home, ev.odds_draw, ev.odds_away],
        [ev.lay_odds_home, ev.lay_odds_draw, ev.lay_odds_away],
        max_overround=1.07,
    )
    assert dv.ok
    assert sum(dv.fair_probs) == pytest.approx(1.0, abs=1e-9)
    p_mid_h = 0.5 * (1.0 / 2.00 + 1.0 / 2.10)
    p_mid_d = 0.5 * (1.0 / 3.50 + 1.0 / 3.60)
    p_mid_a = 0.5 * (1.0 / 4.20 + 1.0 / 4.40)
    tot = p_mid_h + p_mid_d + p_mid_a
    assert dv.fair_probs[0] == pytest.approx(p_mid_h / tot, abs=1e-6)
    assert dv.fair_probs[1] == pytest.approx(p_mid_d / tot, abs=1e-6)
    assert dv.fair_probs[2] == pytest.approx(p_mid_a / tot, abs=1e-6)


@pytest.mark.asyncio
async def test_soccer_3way_no_leg_duplicate_guard_and_clv_migration(tmp_path: Path) -> None:
    from bot_poly_sport import SportValueBot
    from src.odds_client import OddsFetchReport

    # 1) Create a legacy DB WITHOUT CLV columns to verify idempotent ALTER TABLE migration
    db_file = tmp_path / "sim_sport_legacy.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE bots_state (
            bot_id TEXT PRIMARY KEY,
            initial_balance_usd REAL NOT NULL DEFAULT 2000.0,
            cash_usd REAL NOT NULL,
            peak_equity_usd REAL NOT NULL,
            daily_start_equity_usd REAL NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            pause_reason TEXT,
            updated_at TEXT NOT NULL
        );
        INSERT INTO bots_state VALUES ('poly_sport', 2000.0, 2000.0, 2000.0, 2000.0, 1, NULL, '2026-12-15T00:00:00Z');
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id TEXT NOT NULL, condition_id TEXT NOT NULL, event_slug TEXT NOT NULL,
            question TEXT NOT NULL, sport TEXT NOT NULL, league TEXT NOT NULL,
            match_title TEXT NOT NULL, home_team TEXT NOT NULL, away_team TEXT NOT NULL,
            start_time_utc TEXT NOT NULL, outcome TEXT NOT NULL, token_id TEXT NOT NULL,
            odds_provider TEXT NOT NULL, sharp_book TEXT NOT NULL, sharp_decimal_odds REAL NOT NULL,
            overround REAL NOT NULL, fair_prob REAL NOT NULL, entry_vwap REAL NOT NULL,
            effective_price REAL NOT NULL, edge_at_entry REAL NOT NULL, shares REAL NOT NULL,
            cost_usd REAL NOT NULL, fee_usd REAL NOT NULL DEFAULT 0.0,
            exit_price REAL, payout_usd REAL, pnl_usd REAL,
            status TEXT NOT NULL DEFAULT 'OPEN', opened_at TEXT NOT NULL, closed_at TEXT
        );
        """
    )
    conn.commit()
    conn.close()

    future_start_dt = datetime.now(timezone.utc) + timedelta(hours=4)
    future_start_str = future_start_dt.strftime("%Y-%m-%d %H:%M:%S+00")
    soccer_ev = (
        "soccer",
        {
            "id": "ev_epl_no",
            "slug": "epl-arsenal-vs-chelsea",
            "title": "Arsenal vs. Chelsea",
            "markets": [
                {
                    "conditionId": "0xc_ars",
                    "question": "Will Arsenal win on 2026-12-20?",
                    "outcomes": ["Yes", "No"],
                    "clobTokenIds": ["tok_ars_yes", "tok_ars_no"],
                    "gameStartTime": future_start_str,
                    "feeSchedule": {"rate": 0.05, "exponent": 1},
                    "active": True,
                    "closed": False,
                },
                {
                    "conditionId": "0xc_draw",
                    "question": "Will Arsenal vs. Chelsea end in a draw?",
                    "outcomes": ["Yes", "No"],
                    "clobTokenIds": ["tok_draw_yes", "tok_draw_no"],
                    "gameStartTime": future_start_str,
                    "feeSchedule": {"rate": 0.05, "exponent": 1},
                    "active": True,
                    "closed": False,
                },
                {
                    "conditionId": "0xc_che",
                    "question": "Will Chelsea win on 2026-12-20?",
                    "outcomes": ["Yes", "No"],
                    "clobTokenIds": ["tok_che_yes", "tok_che_no"],
                    "gameStartTime": future_start_str,
                    "feeSchedule": {"rate": 0.05, "exponent": 1},
                    "active": True,
                    "closed": False,
                },
            ],
        },
    )

    cfg = BotConfig(
        db_path=str(db_file),
        sibling_copy_db_path=str(tmp_path / "nonexistent_copy.db"),
        sports=["soccer"],
        min_edge=0.025,
        fee_schedule_rate=0.05,
        clv_capture_window_minutes=15.0,
    )
    bot = SportValueBot(cfg)
    await bot.db.connect(initial_balance_usd=2000.0)
    try:
        # Verify CLV columns were added safely via ALTER TABLE
        cols = [r["name"] for r in await (await bot.db.conn.execute("PRAGMA table_info(positions)")).fetchall()]
        for expected_col in ("sharp_fair_entry", "sharp_fair_close", "sharp_close_captured_at", "clv_prob_diff"):
            assert expected_col in cols

        # Sharp line: Arsenal 2.50 (~0.39), Draw 3.40 (~0.29), Chelsea 3.10 (~0.32) -> Arsenal (No) fair ~ 0.61!
        # Price Polymarket YES legs fairly, but make Arsenal (No) cheap at 0.50 (eff 0.5125 -> +9.7% edge!)
        async def _mock_poly_events(*args, **kwargs):
            return [soccer_ev]

        async def _mock_book(token_id: str):
            if token_id == "tok_ars_no":
                return {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]}
            return {"bids": [{"price": "0.78", "size": "500"}], "asks": [{"price": "0.80", "size": "500"}]}

        sharp_ev_entry = SharpEvent(
            event_id="ps3838:500",
            sport="soccer",
            league="EPL",
            home_team="Arsenal",
            away_team="Chelsea",
            start_time_utc=future_start_dt,
            bookmaker="pinnacle_ps3838",
            odds_home=2.50,
            odds_draw=3.40,
            odds_away=3.10,
            is_three_way=True,
        )

        async def _mock_sharp_entry(*args, **kwargs):
            return OddsFetchReport(
                ok=True,
                provider_used="pinnacle_ps3838",
                status="ok",
                events=[sharp_ev_entry],
            )

        bot.poly_client.fetch_upcoming_sports_events = _mock_poly_events  # type: ignore[method-assign]
        bot.poly_client.fetch_orderbook = _mock_book  # type: ignore[method-assign]
        bot.odds_client.fetch_sharp_events = _mock_sharp_entry  # type: ignore[method-assign]

        # Scan 1: MUST evaluate 3 NO legs and open Arsenal (No) with V3 fee
        sum1 = await bot.run_scan_cycle()
        assert sum1["trades_opened"] == 1
        assert sum1["no_legs_evaluated"] == 3
        open_pos = await bot.db.get_open_positions()
        assert len(open_pos) == 1
        pos = open_pos[0]
        assert pos.outcome == "Arsenal (No)"
        assert pos.token_id == "tok_ars_no"
        assert pos.effective_price == pytest.approx(0.5125, abs=1e-4)
        assert pos.sharp_fair_entry == pytest.approx(pos.fair_prob, abs=1e-4)
        assert pos.sharp_fair_close is None

        # Scan 2: even if Chelsea (Yes) becomes super cheap, per-match guard MUST block 2nd/opposite leg!
        async def _mock_book_opp(token_id: str):
            if token_id == "tok_che_yes":
                return {"bids": [{"price": "0.19", "size": "500"}], "asks": [{"price": "0.20", "size": "500"}]}
            return {"bids": [{"price": "0.78", "size": "500"}], "asks": [{"price": "0.80", "size": "500"}]}

        bot.poly_client.fetch_orderbook = _mock_book_opp  # type: ignore[method-assign]
        sum2 = await bot.run_scan_cycle()
        assert sum2["trades_opened"] == 0
        assert sum2["skip_counts"].get("SKIP_DUPLICATE_MATCH") == 1
        assert len(await bot.db.get_open_positions()) == 1

        # CLV capture: move simulated clock to T-10m before kickoff with Arsenal drifting to 2.90
        # (Arsenal Win fair drops -> Arsenal (No) closing fair RISES -> positive CLV!)
        sharp_ev_close = SharpEvent(
            event_id="ps3838:500",
            sport="soccer",
            league="EPL",
            home_team="Arsenal",
            away_team="Chelsea",
            start_time_utc=future_start_dt,
            bookmaker="pinnacle_ps3838",
            odds_home=2.90,
            odds_draw=3.30,
            odds_away=2.70,
            is_three_way=True,
        )
        t_minus_10m = future_start_dt - timedelta(minutes=10)
        clv_cnt = await bot._update_open_positions_clv([sharp_ev_close], t_minus_10m)
        assert clv_cnt == 1
        pos_after = (await bot.db.get_open_positions())[0]
        assert pos_after.sharp_fair_close is not None
        assert pos_after.sharp_close_captured_at is not None
        assert pos_after.clv_prob_diff is not None
        assert pos_after.sharp_fair_close > pos_after.sharp_fair_entry
        assert pos_after.clv_prob_diff > 0.03
        assert await bot.db.verify_accounting() is True
    finally:
        await bot.odds_client.aclose()
        await bot.poly_client.aclose()
        await bot.tg.aclose()
        await bot.db.close()
