"""Comprehensive unit tests for sim_poly_maker (Equal-Share, scoring, pessimistic fills, risk & accounting)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.config import MacroCalendarEvent, MakerConfig
from src.db import MakerDB
from src.quoting import (
    calc_taker_fee_usd,
    combine_two_sided_score,
    compute_book_competition,
    compute_equal_share_quote,
    estimate_rewards_for_quote,
    normalize_max_spread_usd,
    parse_orderbook,
    quadratic_level_score,
)
from src.risk import (
    VolatilityCircuitBreaker,
    check_macro_calendar_stop,
    evaluate_portfolio_kill_switch,
)
from src.scanner import (
    CandidateMarket,
    analyze_72h_volatility,
    canonical_event_key,
    is_excluded_sports_or_short_crypto,
    select_maker_basket,
)
from src.simulator import MakerEngine, PaperExecutionAdapter


def _make_raw_book(
    token_id: str,
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    *,
    tick_size: float = 0.001,
) -> dict:
    return {
        "asset_id": token_id,
        "tick_size": str(tick_size),
        "min_order_size": "5",
        "bids": [{"price": str(p), "size": str(s)} for p, s in bids],
        "asks": [{"price": str(p), "size": str(s)} for p, s in asks],
    }


# ------------------------------------------------------------------
# 1. Equal-Share Quoting & Tick-Size Rounding
# ------------------------------------------------------------------


def test_equal_share_skewed_mid_018_satisfies_min_size_200_where_50_50_fails() -> None:
    """At mid=0.18, v=4.5c, min_size=200 on $300: naive 50/50 USD fails on NO leg (150/0.797=188 < 200),
    whereas Equal-Share allocates equal N=314 shares >= 200 on BOTH YES and NO legs."""
    # Demonstrate $300 edge case first
    q300 = compute_equal_share_quote(
        midpoint=0.180,
        max_spread_usd=0.045,
        tick_size=0.001,
        min_size=200,
        slot_capital_usd=300.0,
        offset_ratio=0.50,
        best_bid=0.175,
        best_ask=0.185,
    )
    # Outward rounding from 0.180 +/- 0.0225: yes_bid=0.157, yes_ask=0.203 -> no_bid=0.797
    assert q300.yes_bid == pytest.approx(0.157, abs=1e-6)
    assert q300.yes_ask == pytest.approx(0.203, abs=1e-6)
    assert q300.no_bid == pytest.approx(0.797, abs=1e-6)
    assert q300.yes_shares == q300.no_shares == 314
    assert q300.yes_shares >= 200 and q300.no_shares >= 200
    assert q300.is_two_sided_eligible is True
    assert q300.total_notional_usd <= 300.0

    # Standard $1,000 slot at mid=0.18 with tick=0.01 (outward rounding: 0.15 & 0.21 -> no_bid=0.79)
    q1000 = compute_equal_share_quote(
        midpoint=0.18,
        max_spread_usd=0.045,
        tick_size=0.01,
        min_size=200,
        slot_capital_usd=1000.0,
        offset_ratio=0.50,
        best_bid=0.17,
        best_ask=0.19,
    )
    assert q1000.yes_bid == pytest.approx(0.15, abs=1e-6)
    assert q1000.yes_ask == pytest.approx(0.21, abs=1e-6)
    assert q1000.no_bid == pytest.approx(0.79, abs=1e-6)
    assert q1000.yes_shares == q1000.no_shares == 1063
    assert q1000.yes_bid < 0.19 and q1000.yes_ask > 0.17  # strictly non-crossing
    assert q1000.is_two_sided_eligible is True


# ------------------------------------------------------------------
# 2. Quadratic Scoring (c = 3.0), Pool Dilution & bids[-1]/asks[-1]
# ------------------------------------------------------------------


def test_quadratic_scoring_c3_dilution_and_book_array_order() -> None:
    """Verify bids[-1]=best_bid, asks[-1]=best_ask, c=3.0 Q_comp, self-dilution Q_our/(Q_comp+Q_our),
    and single-sided 1/3 penalty inside [0.10, 0.90] vs 0 outside."""
    # Polymarket POST /books order: bids ascending, asks descending
    raw = _make_raw_book(
        "tok_yes",
        bids=[(0.01, 50000), (0.46, 500), (0.48, 1000), (0.49, 100)],  # 0.49 has size 100 < min_size 200 -> ignored!
        asks=[(0.99, 50000), (0.54, 400), (0.52, 800), (0.51, 50)],  # 0.51 has size 50 < min_size 200 -> ignored!
        tick_size=0.01,
    )
    book = parse_orderbook(raw)
    assert book is not None
    assert book.best_bid == pytest.approx(0.49)
    assert book.best_ask == pytest.approx(0.51)
    assert book.midpoint == pytest.approx(0.50)
    assert book.spread == pytest.approx(0.02)

    v = normalize_max_spread_usd(4.5)  # 4.5 cents -> $0.045
    assert v == pytest.approx(0.045)

    comp = compute_book_competition(book, max_spread_usd=v, min_size=200)
    # Qualifying bids: 0.46 (dist=0.04, size=500), 0.48 (dist=0.02, size=1000); 0.49 skipped (<200)
    exp_qb = quadratic_level_score(0.045, 0.04, 500, 200) + quadratic_level_score(0.045, 0.02, 1000, 200)
    # Qualifying asks: 0.54 (dist=0.04, size=400), 0.52 (dist=0.02, size=800); 0.51 skipped (<200)
    exp_qa = quadratic_level_score(0.045, 0.04, 400, 200) + quadratic_level_score(0.045, 0.02, 800, 200)
    exp_qcomp = min(exp_qb, exp_qa) + abs(exp_qb - exp_qa) / 3.0
    assert comp.q_bid_comp == pytest.approx(exp_qb, rel=1e-5)
    assert comp.q_ask_comp == pytest.approx(exp_qa, rel=1e-5)
    assert comp.q_comp == pytest.approx(exp_qcomp, rel=1e-5)

    # Our quote at s=0.50v on $1,000 slot -> self-diluted share Q_our / (Q_comp + Q_our)
    quote = compute_equal_share_quote(
        midpoint=0.50,
        max_spread_usd=0.045,
        tick_size=0.001,
        min_size=200,
        slot_capital_usd=1000.0,
        offset_ratio=0.50,
        best_bid=0.49,
        best_ask=0.51,
    )
    rew = estimate_rewards_for_quote(
        quote,
        book_comp=comp,
        daily_pool_usd=100.0,
        max_spread_usd=0.045,
        min_size=200,
    )
    assert rew.q_our > 0.0
    assert rew.pool_share == pytest.approx(rew.q_our / (comp.q_comp + rew.q_our), rel=1e-6)
    assert rew.est_daily_usd == pytest.approx(rew.pool_share * 100.0, rel=1e-5)
    assert rew.est_minute_usd == pytest.approx(rew.est_daily_usd / 1440.0, rel=1e-5)

    # Single-sided inside [0.10, 0.90] -> 1/3 penalty; outside [0.10, 0.90] -> 0
    assert combine_two_sided_score(300.0, 0.0, midpoint=0.50, c_penalty=3.0) == pytest.approx(100.0)
    assert combine_two_sided_score(300.0, 0.0, midpoint=0.08, c_penalty=3.0) == pytest.approx(0.0)
    assert combine_two_sided_score(300.0, 0.0, midpoint=0.92, c_penalty=3.0) == pytest.approx(0.0)


# ------------------------------------------------------------------
# 3. Daily $1.00 Payout Threshold (Burn < $1.00 vs Credit >= $1.00)
# ------------------------------------------------------------------


def test_daily_rewards_burn_below_1_usd_and_payout_above_1_usd(tmp_path: Path) -> None:
    """At 00:00 UTC rollover: accrued < $1.00 is burned ($0 to cash_usd, REWARD_BURNED_BELOW_MIN);
    accrued >= $1.00 is paid into cash_usd & realized_pnl (REWARD_PAYOUT); accounting_ok stays True."""

    async def _run() -> None:
        db = MakerDB(tmp_path / "maker_payout.db")
        await db.connect(initial_balance_usd=5000.0)

        # Day 1: accrue $0.87 (< $1.00 threshold) -> MUST BURN to $0.00!
        await db.record_reward_tick(
            utc_date="2026-12-27",
            condition_id="0xc1",
            tier="TIER_A",
            status="QUOTING",
            midpoint=0.50,
            q_our=200.0,
            q_comp=10000.0,
            daily_pool_usd=100.0,
            reward_usd=0.87,
            now_iso="2026-12-27T23:59:00Z",
        )
        res_burn = await db.settle_daily_rewards_for_date(
            "2026-12-27", min_payout_usd=1.00, now_iso="2026-12-28T00:00:01Z"
        )
        assert res_burn["status"] == "BURNED"
        assert res_burn["paid_usd"] == 0.0
        assert res_burn["burned_usd"] == pytest.approx(0.87)
        st1 = await db.get_bot_state()
        assert st1["cash_usd"] == pytest.approx(5000.0)
        acct1 = await db.check_accounting()
        assert acct1["accounting_ok"] is True

        cur_b = await db.conn.execute(
            "SELECT action, size_usd, pnl_usd FROM trades_log WHERE action = 'REWARD_BURNED_BELOW_MIN'"
        )
        row_b = await cur_b.fetchone()
        assert row_b is not None and float(row_b["pnl_usd"]) == 0.0

        # Day 2: accrue $14.50 (>= $1.00 threshold) -> MUST PAY into cash_usd & realized_pnl!
        await db.record_reward_tick(
            utc_date="2026-12-28",
            condition_id="0xc1",
            tier="TIER_A",
            status="QUOTING",
            midpoint=0.50,
            q_our=500.0,
            q_comp=5000.0,
            daily_pool_usd=200.0,
            reward_usd=14.50,
            now_iso="2026-12-28T23:59:00Z",
        )
        res_pay = await db.settle_daily_rewards_for_date(
            "2026-12-28", min_payout_usd=1.00, now_iso="2026-12-29T00:00:01Z"
        )
        assert res_pay["status"] == "PAID"
        assert res_pay["paid_usd"] == pytest.approx(14.50)
        st2 = await db.get_bot_state()
        assert st2["cash_usd"] == pytest.approx(5014.50)
        acct2 = await db.check_accounting()
        assert acct2["accounting_ok"] is True
        assert acct2["realized_pnl_usd"] == pytest.approx(14.50)

        await db.close()

    asyncio.run(_run())


# ------------------------------------------------------------------
# 4. Pessimistic Engine: Touch=0%, Break+500ms=100%, CTF Merge, ADVERSE_UNLOAD
# ------------------------------------------------------------------


def test_pessimistic_fills_touch_vs_break_500ms_cancel_race_merge_and_adverse_unload(tmp_path: Path) -> None:
    """Verify full pessimistic lifecycle:
    - Touch price == our_limit -> 0% fill;
    - Break during +500ms cancel latency -> 100% toxic fill;
    - Break after +500ms cancel lands -> 0% fill;
    - Both YES + NO inventory -> instant CTF merge to $1.00/pair;
    - Unrealized <= -5c/share -> forced ADVERSE_UNLOAD at best_bid minus taker fee;
    - accounting_ok == True at EVERY step."""

    async def _run() -> None:
        t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        adapter = PaperExecutionAdapter(cancel_latency_ms=500)
        quote = compute_equal_share_quote(
            midpoint=0.50,
            max_spread_usd=0.04,
            tick_size=0.01,
            min_size=100,
            slot_capital_usd=1000.0,
            offset_ratio=0.50,
            best_bid=0.49,
            best_ask=0.51,
        )
        # yes_bid=0.48, yes_ask=0.52 (no_bid=0.48), shares=1041
        assert quote.yes_bid == pytest.approx(0.48)
        assert quote.no_bid == pytest.approx(0.48)
        adapter.place_or_replace_quotes("0xm1", quote, now_utc=t0)

        # 1) Exact touch (best_ask == 0.48, best_bid == 0.47) -> 0% fill!
        fills_touch = adapter.evaluate_market_tick("0xm1", best_bid=0.47, best_ask=0.48, now_utc=t0 + timedelta(seconds=1))
        assert fills_touch == []

        # 2) Cancel at t0+2s; market breaks yes_bid at t0+2.25s (within +500ms cancel latency!) -> 100% toxic fill!
        adapter.cancel_market_quotes("0xm1", now_utc=t0 + timedelta(seconds=2))
        fills_race = adapter.evaluate_market_tick(
            "0xm1", best_bid=0.46, best_ask=0.47, now_utc=t0 + timedelta(seconds=2, milliseconds=250)
        )
        assert len(fills_race) == 1
        assert fills_race[0].side == "YES"
        assert fills_race[0].fill_price == pytest.approx(0.48)
        assert fills_race[0].shares == quote.yes_shares
        assert "cancel_race_500ms" in fills_race[0].trigger_reason

        # 3) Cancel another quote at t0+5s; break at t0+5.6s (>500ms) -> cancel landed, 0% fill!
        adapter.place_or_replace_quotes("0xm1", quote, now_utc=t0 + timedelta(seconds=4))
        adapter.cancel_market_quotes("0xm1", now_utc=t0 + timedelta(seconds=5))
        fills_after = adapter.evaluate_market_tick(
            "0xm1", best_bid=0.45, best_ask=0.46, now_utc=t0 + timedelta(seconds=5, milliseconds=600)
        )
        assert fills_after == []

        # 4) DB persistence: toxic YES fill + toxic NO fill -> instant CTF merge -> $1.00/pair + accounting_ok=True
        db = MakerDB(tmp_path / "maker_sim.db")
        await db.connect(initial_balance_usd=5000.0)
        mkt_row = {
            "slot_index": 1,
            "condition_id": "0xm1",
            "event_slug": "fed-june-2027",
            "event_title": "Fed June 2027",
            "question": "Fed June 2027 No Change?",
            "tier": "TIER_A",
            "yes_token_id": "tok_y1",
            "no_token_id": "tok_n1",
            "end_date": "2027-06-18T00:00:00Z",
            "tick_size": 0.01,
            "rewards_min_size": 100.0,
            "rewards_max_spread": 0.04,
            "daily_pool_usd": 300.0,
            "fee_type": "economics_fees",
            "fee_rate": 0.01,
            "fee_exponent": 1.0,
            "slot_capital_usd": 1000.0,
            "midpoint": 0.50,
            "best_bid": 0.49,
            "best_ask": 0.51,
            "spread_usd": 0.02,
            "status": "QUOTING",
        }
        await db.upsert_market_slot(mkt_row, now_iso="2026-12-28T12:00:00Z")

        # Fill 200 YES @ 0.48 ($96) and 200 NO @ 0.48 ($96) -> merge 200 pairs -> $200 payout -> +$8.00 merge PnL!
        ok_y, _ = await db.record_toxic_fill(market=mkt_row, side="YES", price=0.48, shares=200.0, note="break_yes")
        ok_n, _ = await db.record_toxic_fill(market=mkt_row, side="NO", price=0.48, shares=200.0, note="break_no")
        assert ok_y and ok_n
        m_sh, m_pnl, cash_after_merge = await db.execute_ctf_merge(condition_id="0xm1", now_iso="2026-12-28T12:01:00Z")
        assert m_sh == pytest.approx(200.0)
        assert m_pnl == pytest.approx(8.00)
        assert cash_after_merge == pytest.approx(5008.00)
        assert (await db.check_accounting())["accounting_ok"] is True

        # 5) Forced ADVERSE_UNLOAD: fill 500 YES @ 0.48 ($240), bid crashes to 0.42 (-6c <= -5c) -> exit @ 0.42 - fee!
        ok_y2, _ = await db.record_toxic_fill(market=mkt_row, side="YES", price=0.48, shares=500.0, note="toxic_drop")
        assert ok_y2
        fee = calc_taker_fee_usd(500.0, 0.42, fee_rate=0.01, fee_exponent=1.0)
        assert fee == pytest.approx(500.0 * 0.01 * 0.42 * 0.58, rel=1e-5)
        net_proc, unload_pnl, cash_after_unload = await db.execute_adverse_unload(
            condition_id="0xm1",
            side="YES",
            exit_bid_price=0.42,
            fee_usd=fee,
            reason="adverse_move",
            now_iso="2026-12-28T12:02:00Z",
        )
        expected_net = 500.0 * 0.42 - fee
        assert net_proc == pytest.approx(expected_net, abs=1e-3)
        assert unload_pnl == pytest.approx(expected_net - 240.0, abs=1e-3)
        assert unload_pnl < -30.0  # real loss + taker fee!
        assert cash_after_unload == pytest.approx(5008.0 + unload_pnl, abs=1e-3)
        acct = await db.check_accounting()
        assert acct["accounting_ok"] is True
        assert acct["diff_usd"] == pytest.approx(0.0, abs=1e-3)
        await db.close()

    asyncio.run(_run())


# ------------------------------------------------------------------
# 5. Volatility Circuit Breaker (30m COOLDOWN, $0 Rewards), Calendar Stop & Scanner
# ------------------------------------------------------------------


def test_circuit_breaker_30m_cooldown_zero_rewards_and_calendar_stop(tmp_path: Path) -> None:
    """|Δmid| >= 2.0c in 60s -> 30-min COOLDOWN with $0 rewards and forced ADVERSE_UNLOAD if inventory held."""

    async def _run() -> None:
        clock = [datetime(2026, 12, 28, 14, 0, 0, tzinfo=timezone.utc)]
        cfg = MakerConfig(db_path=str(tmp_path / "maker_cb.db"))
        cfg.risk.macro_events = (MacroCalendarEvent(name="FOMC Test", ts_utc="2026-12-28T19:00:00Z"),)
        db = MakerDB(cfg.db_path)
        await db.connect(initial_balance_usd=5000.0)

        # Dummy API never called since we pass books_override
        class _DummyAPI:
            http_429_count = 0
            http_5xx_count = 0

        engine = MakerEngine(cfg=cfg, db=db, api=_DummyAPI(), now_fn=lambda: clock[0])  # type: ignore[arg-type]
        mkt_row = {
            "slot_index": 1,
            "condition_id": "0xcb1",
            "event_slug": "us-election-2028",
            "event_title": "US Election 2028",
            "question": "Calm Tier-A Market",
            "tier": "TIER_A",
            "yes_token_id": "tok_cb_y",
            "no_token_id": "tok_cb_n",
            "end_date": "2028-11-08T00:00:00Z",
            "tick_size": 0.001,
            "rewards_min_size": 100.0,
            "rewards_max_spread": 0.045,
            "daily_pool_usd": 300.0,
            "fee_type": "zero_fees",
            "fee_rate": 0.0,
            "fee_exponent": 1.0,
            "slot_capital_usd": 1000.0,
            "midpoint": 0.50,
            "best_bid": 0.495,
            "best_ask": 0.505,
            "spread_usd": 0.01,
            "status": "QUOTING",
        }
        await db.upsert_market_slot(mkt_row, now_iso=clock[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
        await engine.load_existing_markets()

        book1 = parse_orderbook(
            _make_raw_book("tok_cb_y", [(0.48, 2000), (0.495, 500)], [(0.52, 2000), (0.505, 500)])
        )
        assert book1 is not None
        r1 = await engine.run_reward_tick_once(books_override={"tok_cb_y": book1})
        assert r1["tick_reward_usd"] > 0.0
        assert r1["quoting_markets"] == 1
        assert r1["accounting_ok"] is True

        # 30s later: sudden +2.5c jump (mid 0.500 -> 0.525) triggers Volatility Circuit Breaker!
        clock[0] = clock[0] + timedelta(seconds=30)
        book_jump = parse_orderbook(
            _make_raw_book("tok_cb_y", [(0.505, 2000), (0.520, 500)], [(0.545, 2000), (0.530, 500)])
        )
        assert book_jump is not None
        r2 = await engine.run_reward_tick_once(books_override={"tok_cb_y": book_jump})
        assert r2["tick_reward_usd"] == 0.0
        assert r2["quoting_markets"] == 0
        assert engine.circuit_breaker.is_in_cooldown("0xcb1", clock[0]) is True

        # 10 min later (still inside 30-min cooldown): STILL $0.00 rewards!
        clock[0] = clock[0] + timedelta(minutes=10)
        r3 = await engine.run_reward_tick_once(books_override={"tok_cb_y": book_jump})
        assert r3["tick_reward_usd"] == 0.0
        cur_t = await db.conn.execute("SELECT reward_usd, zero_reason, status FROM maker_reward_ticks ORDER BY id DESC LIMIT 1")
        t_row = await cur_t.fetchone()
        assert float(t_row["reward_usd"]) == 0.0
        assert t_row["status"] == "COOLDOWN"
        assert "CIRCUIT_BREAKER" in str(t_row["zero_reason"])

        # 25 min later (35m > 30m cooldown): resumes QUOTING and earns rewards!
        clock[0] = clock[0] + timedelta(minutes=25)
        r4 = await engine.run_reward_tick_once(books_override={"tok_cb_y": book_jump})
        assert r4["tick_reward_usd"] > 0.0
        assert r4["quoting_markets"] == 1

        # Macro calendar stop: 15 min before FOMC (18:45 UTC) -> $0.00 rewards!
        cal_hit = check_macro_calendar_stop(
            cfg.risk.macro_events,
            now_utc=datetime(2026, 12, 28, 18, 45, 0, tzinfo=timezone.utc),
            before_minutes=30,
            after_minutes=30,
        )
        assert cal_hit.active is True and "FOMC Test" in cal_hit.reason

        clock[0] = datetime(2026, 12, 28, 18, 45, 0, tzinfo=timezone.utc)
        r_cal = await engine.run_reward_tick_once(books_override={"tok_cb_y": book_jump})
        assert r_cal["tick_reward_usd"] == 0.0
        assert r_cal["calendar_stop"] == "FOMC Test"
        assert r_cal["accounting_ok"] is True

        # Portfolio Bid-MTM Kill-Switch check (-5% daily / -10% peak)
        ks_daily = evaluate_portfolio_kill_switch(
            mtm_equity_usd=4740.0,
            daily_start_equity_usd=5000.0,
            peak_equity_usd=5000.0,
            consecutive_api_errors=0,
            cfg=cfg.risk,
        )
        assert ks_daily.tripped is True and "DAILY_LOSS" in ks_daily.reason

        await db.close()

    asyncio.run(_run())


def test_scanner_filters_sports_short_crypto_72h_vol_and_event_uniqueness() -> None:
    """Scanner excludes sports/short-crypto, enforces 72h volatility limits, and picks 3 Tier-A + 2 Tier-B
    with strictly max 1 market per event_slug."""
    excl_sport, _ = is_excluded_sports_or_short_crypto(
        question="Will Lakers win?", slug="nba-lal-gsw", fee_type="sports_fees_v3"
    )
    assert excl_sport is True
    excl_crypto, _ = is_excluded_sports_or_short_crypto(
        question="Bitcoin Up or Down 15m", slug="btc-updown-15m-12345"
    )
    assert excl_crypto is True
    excl_calm, _ = is_excluded_sports_or_short_crypto(
        question="Will the Fed cut rates by 25 bps in June 2027?",
        slug="fed-june-2027-cut-25",
        event_slug="fed-decision-in-june-2027",
        fee_type="economics_fees",
    )
    assert excl_calm is False

    now = datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc)
    # 72h hourly history with 1 jump of 2.5c (allowed) vs toxic jump of 6.0c (rejected)
    pts_calm = [
        {"timestamp": int((now - timedelta(hours=72 - i)).timestamp()), "price": 0.50 + (0.024 if i >= 40 else 0.0)}
        for i in range(72)
    ]
    cnt_c, max_c, j2_c = analyze_72h_volatility(pts_calm, now_utc=now)
    assert cnt_c >= 70 and max_c == pytest.approx(0.024) and j2_c == 1

    pts_toxic = [
        {"timestamp": int((now - timedelta(hours=72 - i)).timestamp()), "price": 0.50 + (0.06 if i >= 30 else 0.0)}
        for i in range(72)
    ]
    _, max_t, _ = analyze_72h_volatility(pts_toxic, now_utc=now)
    assert max_t == pytest.approx(0.06)

    # Build 4 Tier-A candidates (2 share same event_slug!) + 2 Tier-B candidates -> must pick 3 unique Tier-A + 2 Tier-B
    cfg = MakerConfig()
    book = parse_orderbook(_make_raw_book("tok", [(0.48, 60000), (0.495, 1000)], [(0.52, 60000), (0.505, 1000)]))
    assert book is not None
    quote = compute_equal_share_quote(midpoint=0.50, max_spread_usd=0.045, tick_size=0.001, min_size=100, slot_capital_usd=1000.0)
    comp_a = compute_book_competition(book, max_spread_usd=0.045, min_size=100)
    book_b = parse_orderbook(_make_raw_book("tokb", [(0.48, 8000), (0.495, 500)], [(0.52, 8000), (0.505, 500)]))
    assert book_b is not None
    comp_b = compute_book_competition(book_b, max_spread_usd=0.045, min_size=100)

    def _cand(cid: str, ev: str, pool: float, comp_m, max_j: float, j2: int, est_d: float) -> CandidateMarket:
        rew = estimate_rewards_for_quote(quote, book_comp=comp_m, daily_pool_usd=pool, max_spread_usd=0.045, min_size=100)
        rew.est_daily_usd = est_d
        return CandidateMarket(
            condition_id=cid,
            event_slug=ev,
            event_title=ev,
            event_key=canonical_event_key(ev),
            question=f"Market {cid}",
            yes_token_id=f"y_{cid}",
            no_token_id=f"n_{cid}",
            end_date="2027-06-30T00:00:00Z",
            dte_days=180.0,
            neg_risk=False,
            neg_risk_market_id="",
            tick_size=0.001,
            rewards_min_size=100.0,
            rewards_max_spread=0.045,
            daily_pool_usd=pool,
            volume_24h_usd=20000.0,
            one_day_price_change=0.01,
            fee_type="zero_fees",
            fee_rate=0.0,
            fee_exponent=1.0,
            book=book,
            comp=comp_m,
            quote=quote,
            reward=rew,
            vol_points_72h=72,
            max_1h_jump_72h=max_j,
            jumps_ge_2c_72h=j2,
        )

    cands = [
        _cand("a1", "fed-june-2027", 500.0, comp_a, 0.015, 0, 8.0),
        _cand("a1_dup", "fed-june-2027", 450.0, comp_a, 0.012, 0, 7.5),  # same event_slug -> blocked!
        _cand("a2", "us-pres-2028", 400.0, comp_a, 0.010, 0, 6.0),
        _cand("a3", "eu-rates-2027", 300.0, comp_a, 0.020, 1, 5.0),
        _cand("b1", "figure-ai-2028", 60.0, comp_b, 0.020, 1, 9.5),
        _cand("b2", "openai-ipo-2027", 50.0, comp_b, 0.030, 2, 8.2),
        _cand("toxic", "wild-market", 200.0, comp_b, 0.060, 5, 25.0),  # fails 72h vol!
    ]
    selected, _, _ = select_maker_basket(audited_candidates=cands, existing_slots=[], cfg=cfg, now_utc=now)
    assert len(selected) == 5
    assert sum(1 for c in selected if c.tier == "TIER_A") == 3
    assert sum(1 for c in selected if c.tier == "TIER_B") == 2
    assert len({c.event_slug for c in selected}) == 5  # strictly 1 per event_slug!
    assert "a1_dup" not in {c.condition_id for c in selected}
    assert "toxic" not in {c.condition_id for c in selected}


def test_inventory_skew_cap_unloading_ws_parsing_and_paper_only_guard(tmp_path: Path) -> None:
    """Skew >= 50% halts filled side & shifts opposite side to 0.25v; WS parses book/price_change;
    non-PAPER execution_mode raises ValueError."""
    from src.ws_client import ClobMarketWebSocket, LiveBookTop

    # 1) Skew cap >= 50% ($500 of $1,000 slot) on YES -> stops YES bid, shifts NO bid closer (0.25v)!
    q_skew = compute_equal_share_quote(
        midpoint=0.50,
        max_spread_usd=0.04,
        tick_size=0.01,
        min_size=100,
        slot_capital_usd=1000.0,
        offset_ratio=0.50,
        unload_offset_ratio=0.25,
        best_bid=0.49,
        best_ask=0.51,
        inv_yes_cost_usd=520.0,
        inv_no_cost_usd=0.0,
        inventory_skew_cap_pct=0.50,
    )
    assert q_skew.mode == "UNLOAD_YES"
    assert q_skew.yes_shares == 0
    assert q_skew.no_shares > 0
    # At 0.25v = 0.01 -> yes_ask = 0.51 (no_bid = 0.49), strictly closer than 0.50v (0.52)
    assert q_skew.yes_ask == pytest.approx(0.51)
    assert q_skew.no_bid == pytest.approx(0.49)

    # 2) WS parser handles book + price_change + best_bid_ask cleanly
    received: list[LiveBookTop] = []

    async def _on_top(top: LiveBookTop) -> None:
        received.append(top)

    async def _run_ws() -> None:
        ws = ClobMarketWebSocket(on_top_update=_on_top)
        await ws.set_asset_ids(["tok_ws_1"])
        await ws._handle_raw_message(
            '{"event_type":"book","asset_id":"tok_ws_1","bids":[{"price":"0.48","size":"300"},{"price":"0.49","size":"500"}],"asks":[{"price":"0.52","size":"300"},{"price":"0.51","size":"400"}]}'
        )
        await ws._handle_raw_message(
            '{"event_type":"price_change","price_changes":[{"asset_id":"tok_ws_1","best_bid":"0.495","best_ask":"0.505"}]}'
        )
        assert len(received) == 2
        assert received[0].midpoint == pytest.approx(0.50)
        assert received[1].midpoint == pytest.approx(0.50)
        assert received[1].best_bid == pytest.approx(0.495)

    asyncio.run(_run_ws())

    # 3) Hard PAPER-only enforcement in MakerConfig.from_file
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text('{"execution_mode": "MICRO_LIVE"}', encoding="utf-8")
    with pytest.raises(ValueError, match="EXECUTION_MODE=PAPER"):
        MakerConfig.from_file(bad_cfg)

