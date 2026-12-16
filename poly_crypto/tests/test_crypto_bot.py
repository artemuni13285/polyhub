from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.config import CryptoBotConfig
from src.db import CryptoDB
from src.deribit_client import parse_deribit_book_summary, parse_deribit_instrument_name
from src.market_parser import (
    MarketType,
    check_already_touched,
    parse_crypto_market,
)
from src.polymarket_api import resolve_position_from_sources
from src.pricing_engine import (
    IVSurface,
    OptionQuote,
    norm_cdf,
    price_parsed_market,
    prob_expiry_above,
    prob_expiry_below,
    prob_expiry_range,
    prob_one_touch_down,
    prob_one_touch_up,
)
from src.sizing import evaluate_side_entry, pick_best_side


NOW = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)


def _iso_after(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_book(bid: float, ask: float, size_shares: float = 5000.0) -> dict:
    return {
        "bids": [{"price": str(bid), "size": str(size_shares)}],
        "asks": [{"price": str(ask), "size": str(size_shares)}],
    }


# ---------------------------------------------------------------------------
# 1. Market Parser Tests
# ---------------------------------------------------------------------------


def test_parse_expiry_above_variants() -> None:
    cases = [
        ("Will BTC be above $100,000 on Dec 18?", "BTC", 100000.0),
        ("BTC above $98k at 12:00 UTC?", "BTC", 98000.0),
        ("Will the price of Bitcoin be above $48,000 on December 14?", "BTC", 48000.0),
        ("Will the price of Bitcoin be greater than $56,000 on December 14?", "BTC", 56000.0),
        ("Will the price of Solana be above $60 on December 19?", "SOL", 60.0),
    ]
    for q, exp_asset, exp_strike in cases:
        res = parse_crypto_market(question=q, end_date_raw=_iso_after(48), now_utc=NOW)
        assert res.ok, f"Expected ok for {q!r}, got {res}"
        assert res.parsed is not None
        assert res.parsed.asset == exp_asset
        assert res.parsed.market_type == MarketType.EXPIRY_ABOVE
        assert res.parsed.strike_low == pytest.approx(exp_strike)
        assert res.parsed.strike_high is None


def test_parse_expiry_below_variants() -> None:
    cases = [
        ("Will ETH close below $3,200 on Dec 16?", "ETH", 3200.0),
        ("Will the price of Bitcoin be less than $38,000 on December 14?", "BTC", 38000.0),
        ("Will the price of Solana be less than $20 on December 17?", "SOL", 20.0),
    ]
    for q, exp_asset, exp_strike in cases:
        res = parse_crypto_market(question=q, end_date_raw=_iso_after(72), now_utc=NOW)
        assert res.ok, f"Expected ok for {q!r}, got {res}"
        assert res.parsed is not None
        assert res.parsed.asset == exp_asset
        assert res.parsed.market_type == MarketType.EXPIRY_BELOW
        assert res.parsed.strike_low == pytest.approx(exp_strike)


def test_parse_expiry_range_variants() -> None:
    cases = [
        ("BTC price on Dec 18: between $96,000 and $98,000?", "BTC", 96000.0, 98000.0),
        ("BTC price on Dec 18: $96k–$98k?", "BTC", 96000.0, 98000.0),
        ("Will the price of Ethereum be between $1,400 and $1,500 on December 16?", "ETH", 1400.0, 1500.0),
        ("Will the price of Solana be between $50 and $60 on December 19?", "SOL", 50.0, 60.0),
    ]
    for q, exp_asset, k1, k2 in cases:
        res = parse_crypto_market(question=q, end_date_raw=_iso_after(72), now_utc=NOW)
        assert res.ok, f"Expected ok for {q!r}, got {res}"
        assert res.parsed is not None
        assert res.parsed.asset == exp_asset
        assert res.parsed.market_type == MarketType.EXPIRY_RANGE
        assert res.parsed.strike_low == pytest.approx(k1)
        assert res.parsed.strike_high == pytest.approx(k2)


def test_parse_one_touch_up_and_down() -> None:
    up_cases = [
        ("Will BTC hit $105,000 before Dec 20?", "BTC", 105000.0),
        ("Will Bitcoin reach $62,000 December 7-13?", "BTC", 62000.0),
        ("Will Solana reach $80 on December 13?", "SOL", 80.0),
    ]
    for q, exp_asset, barrier in up_cases:
        res = parse_crypto_market(question=q, end_date_raw=_iso_after(24), now_utc=NOW)
        assert res.ok, f"Expected ok for {q!r}, got {res}"
        assert res.parsed is not None
        assert res.parsed.asset == exp_asset
        assert res.parsed.market_type == MarketType.ONE_TOUCH_UP
        assert res.parsed.strike_low == pytest.approx(barrier)

    down_cases = [
        ("Will ETH dip to $3,000 by Sunday?", "ETH", 3000.0),
        ("Will ETH drop to $1,200 by Dec 18?", "ETH", 1200.0),
        ("Will Solana dip to $55 on December 13?", "SOL", 55.0),
    ]
    for q, exp_asset, barrier in down_cases:
        res = parse_crypto_market(question=q, end_date_raw=_iso_after(24), now_utc=NOW)
        assert res.ok, f"Expected ok for {q!r}, got {res}"
        assert res.parsed is not None
        assert res.parsed.asset == exp_asset
        assert res.parsed.market_type == MarketType.ONE_TOUCH_DOWN
        assert res.parsed.strike_low == pytest.approx(barrier)


def test_reject_short_term_horizon_and_ambiguous_titles() -> None:
    # Up or Down / 5m / 15m / 1h / 4h -> SKIP_SHORT_TERM
    for q in [
        "Bitcoin Up or Down - December 13, 12:00PM-12:15PM ET",
        "BTC 15m Up or Down",
        "Will ETH go up in the next 1h?",
        "SOL 4h candle green?",
        "BTC 5m price action",
    ]:
        res = parse_crypto_market(question=q, end_date_raw=_iso_after(48), now_utc=NOW)
        assert not res.ok
        assert res.skip_action == "SKIP_SHORT_TERM", f"{q!r} -> {res}"

    # < 6h expiry -> SKIP_SHORT_TERM
    res_3h = parse_crypto_market(
        question="Will the price of Bitcoin be above $48,000 on December 13?",
        end_date_raw=_iso_after(3.0),
        now_utc=NOW,
    )
    assert not res_3h.ok and res_3h.skip_action == "SKIP_SHORT_TERM"

    # > 14d expiry or missing endDate -> SKIP_HORIZON
    res_20d = parse_crypto_market(
        question="Will BTC be above $100,000 on Jan 3?",
        end_date_raw=_iso_after(20 * 24),
        now_utc=NOW,
    )
    assert not res_20d.ok and res_20d.skip_action == "SKIP_HORIZON"

    res_no_end = parse_crypto_market(
        question="Will BTC be above $100,000?",
        end_date_raw=None,
        now_utc=NOW,
    )
    assert not res_no_end.ok and res_no_end.skip_action == "SKIP_HORIZON"

    # Ambiguous / non-price / cross-pair / race markets -> SKIP_PARSE
    bad_questions = [
        "Will ETH/BTC reach 0.0355 December 7-13?",
        "Will Bitcoin dominance be between 53.00% and 54.00% on December 18?",
        "Bitcoin ETF Flows on December 14?",
        "Will the Bitcoin difficulty adjustment at block 979,776 be down more than 7%?",
        "Will Bitcoin have 4 green days the week of December 7?",
        "Will BTC hit $100k before dropping to $50k?",
        "Will BTC not be above $50,000 on Dec 18?",
        "Will SOL flip ETH by Dec 19?",
        "Will Bitcoin reach a new all-time high this week?",
        "Will Bitcoin rally strongly on December 18?",
    ]
    for q in bad_questions:
        res = parse_crypto_market(question=q, end_date_raw=_iso_after(48), now_utc=NOW)
        assert not res.ok, f"Should reject {q!r}"
        assert res.skip_action == "SKIP_PARSE", f"{q!r} -> {res}"


def test_already_touched_barrier_filter() -> None:
    up = parse_crypto_market(
        question="Will BTC reach $50,000 before Dec 18?",
        end_date_raw=_iso_after(48),
        now_utc=NOW,
    ).parsed
    assert up is not None
    # Spot above barrier -> touched
    assert check_already_touched(up, spot_price=50100.0, buffer_pct=0.0025)[0] is True
    # Spot within 0.25% (49900 >= 50000 * 0.9975 = 49875) -> touched
    assert check_already_touched(up, spot_price=49900.0, buffer_pct=0.0025)[0] is True
    # Spot safely below -> ok
    assert check_already_touched(up, spot_price=48000.0, buffer_pct=0.0025)[0] is False

    down = parse_crypto_market(
        question="Will ETH dip to $1,400 before Dec 18?",
        end_date_raw=_iso_after(48),
        now_utc=NOW,
    ).parsed
    assert down is not None
    assert check_already_touched(down, spot_price=1395.0, buffer_pct=0.0025)[0] is True
    assert check_already_touched(down, spot_price=1402.0, buffer_pct=0.0025)[0] is True
    assert check_already_touched(down, spot_price=1500.0, buffer_pct=0.0025)[0] is False


# ---------------------------------------------------------------------------
# 2. Mathematical Pricing Engine & IV Surface Tests
# ---------------------------------------------------------------------------


def test_expiry_probability_symmetry_and_partition() -> None:
    F = 50000.0
    K = 52000.0
    T = 7.0 / 365.0
    sigma = 0.65

    assert norm_cdf(0.0) == pytest.approx(0.5, abs=1e-12)
    assert norm_cdf(1.5) + norm_cdf(-1.5) == pytest.approx(1.0, abs=1e-12)

    p_above = prob_expiry_above(F, K, T, sigma)
    p_below = prob_expiry_below(F, K, T, sigma)
    assert p_above + p_below == pytest.approx(1.0, abs=1e-9)

    # Full partition: (< 46k) + [46k, 54k] + (> 54k) == 1.0
    p_lo = prob_expiry_below(F, 46000.0, T, sigma)
    p_mid = prob_expiry_range(F, 46000.0, 54000.0, T, sigma)
    p_hi = prob_expiry_above(F, 54000.0, T, sigma)
    assert p_lo + p_mid + p_hi == pytest.approx(1.0, abs=1e-9)


def test_one_touch_properties_and_overflow_safety() -> None:
    F = 50000.0
    T = 7.0 / 365.0
    sigma = 0.60

    # Near strike: ONE_TOUCH strictly > EXPIRY and ~2x EXPIRY
    H = 52000.0
    p_exp_up = prob_expiry_above(F, H, T, sigma)
    p_ot_up = prob_one_touch_up(F, H, T, sigma)
    assert p_ot_up > p_exp_up
    assert 1.85 < (p_ot_up / p_exp_up) < 2.15

    L = 48000.0
    p_exp_dn = prob_expiry_below(F, L, T, sigma)
    p_ot_dn = prob_one_touch_down(F, L, T, sigma)
    assert p_ot_dn > p_exp_dn
    assert 1.85 < (p_ot_dn / p_exp_dn) < 2.15

    # Approaches 1.0 (clamped to 0.999) as barrier approaches spot/forward
    assert prob_one_touch_up(F, F * 1.0001, T, sigma) > 0.99
    assert prob_one_touch_down(F, F * 0.9999, T, sigma) > 0.99

    # Far deep downward barrier: no overflow, clean clamped 0.001
    p_extreme_dn = prob_one_touch_down(50000.0, 50.0, T, sigma)
    assert math.isfinite(p_extreme_dn)
    assert p_extreme_dn == pytest.approx(0.001)


def test_iv_surface_smile_and_total_variance_interpolation() -> None:
    t1_dt = NOW + timedelta(days=2)
    t2_dt = NOW + timedelta(days=10)
    t_mid_dt = NOW + timedelta(days=6)

    quotes = [
        # T1 = 2d, F1 = 50000
        OptionQuote(expiry_utc=t1_dt, strike=45000.0, mark_iv=0.70, underlying_price=50000.0, option_type="P"),
        OptionQuote(expiry_utc=t1_dt, strike=50000.0, mark_iv=0.60, underlying_price=50000.0, option_type="C"),
        OptionQuote(expiry_utc=t1_dt, strike=55000.0, mark_iv=0.68, underlying_price=50000.0, option_type="C"),
        # T2 = 10d, F2 = 50200
        OptionQuote(expiry_utc=t2_dt, strike=45000.0, mark_iv=0.76, underlying_price=50200.0, option_type="P"),
        OptionQuote(expiry_utc=t2_dt, strike=50200.0, mark_iv=0.64, underlying_price=50200.0, option_type="C"),
        OptionQuote(expiry_utc=t2_dt, strike=55000.0, mark_iv=0.72, underlying_price=50200.0, option_type="C"),
    ]
    surface = IVSurface.from_quotes(asset="BTC", spot_price=49950.0, quotes=quotes, now_utc=NOW)

    # Check exact total variance interpolation at T = 6d (alpha = 0.5 between 2d and 10d) at K = 45000
    t1 = 2.0 / 365.0
    t2 = 10.0 / 365.0
    t_mid = 6.0 / 365.0
    expected_w = 0.5 * (0.70**2 * t1) + 0.5 * (0.76**2 * t2)
    expected_iv = math.sqrt(expected_w / t_mid)

    pt = surface.interpolate(strike=45000.0, t_years=t_mid)
    assert pt.ok
    assert pt.iv == pytest.approx(expected_iv, rel=1e-4)
    assert pt.forward == pytest.approx(50100.0, rel=1e-4)

    # Wing clamping: strike far below 45000 clamps safely to left wing IV
    pt_wing = surface.interpolate(strike=20000.0, t_years=t1)
    assert pt_wing.ok
    assert pt_wing.iv == pytest.approx(0.70, abs=1e-6)

    # T < T1 (1 day < 2 days, nearest expiry <= 7d) -> uses nearest expiry cleanly
    pt_front = surface.interpolate(strike=50000.0, t_years=1.0 / 365.0)
    assert pt_front.ok
    assert pt_front.iv == pytest.approx(0.60, abs=1e-6)

    # T > T_max (15d > 10d) -> unavailable
    pt_far = surface.interpolate(strike=50000.0, t_years=15.0 / 365.0)
    assert not pt_far.ok

    # Full pricing pipeline through price_parsed_market
    parsed = parse_crypto_market(
        question="Will BTC be above $50,000 on Dec 19?",
        end_date_raw=t_mid_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_utc=NOW,
    ).parsed
    assert parsed is not None
    priced = price_parsed_market(parsed, surface, now_utc=NOW)
    assert priced.ok and priced.prob_yes is not None and priced.prob_no is not None
    assert priced.prob_yes + priced.prob_no == pytest.approx(1.0, abs=1e-6)


def test_deribit_instrument_parsing() -> None:
    btc = parse_deribit_instrument_name("BTC-18DEC26-50000-C")
    assert btc == ("BTC", datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc), 50000.0, "C")

    sol = parse_deribit_instrument_name("SOL_USDC-25DEC26-57d5-P")
    assert sol == ("SOL", datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc), 57.5, "P")

    quotes = parse_deribit_book_summary(
        [
            {"instrument_name": "SOL_USDC-25DEC26-60-C", "mark_iv": 110.5, "underlying_price": 58.0, "open_interest": 100},
            {"instrument_name": "BTC-25DEC26-50000-C", "mark_iv": 60.0, "underlying_price": 48000.0},
            {"instrument_name": "SOL_USDC-25DEC26-99-C", "mark_iv": 0.0, "underlying_price": 58.0},
        ],
        target_asset="SOL",
    )
    assert len(quotes) == 1
    assert quotes[0].mark_iv == pytest.approx(1.105)
    assert quotes[0].strike == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# 3. Risk Management, Resolver & Accounting Tests
# ---------------------------------------------------------------------------


def test_risk_filters_asset_cap_suspect_edge_and_spread() -> None:
    cfg = CryptoBotConfig()

    # Wide spread -> SKIP_SPREAD
    ev_spr = evaluate_side_entry(
        side="YES",
        asset="BTC",
        book=_make_book(0.40, 0.48),
        p_side=0.65,
        current_equity_usd=2000.0,
        cash_usd=2000.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=0.0,
        cfg=cfg,
    )
    assert not ev_spr.eligible and ev_spr.action == "SKIP_SPREAD"

    # Thin book (< $100) -> SKIP_LIQUIDITY
    ev_liq = evaluate_side_entry(
        side="YES",
        asset="BTC",
        book=_make_book(0.48, 0.50, size_shares=80.0),  # $40 depth
        p_side=0.65,
        current_equity_usd=2000.0,
        cash_usd=2000.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=0.0,
        cfg=cfg,
    )
    assert not ev_liq.eligible and ev_liq.action == "SKIP_LIQUIDITY"

    # Suspect edge (> 35%) -> SKIP_SUSPECT_EDGE
    ev_susp = evaluate_side_entry(
        side="YES",
        asset="ETH",
        book=_make_book(0.28, 0.30),
        p_side=0.80,  # ~49.6% edge
        current_equity_usd=2000.0,
        cash_usd=2000.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=0.0,
        cfg=cfg,
    )
    assert not ev_susp.eligible and ev_susp.action == "SKIP_SUSPECT_EDGE"

    # Anti-correlation per-asset cap (SOL max $200, already at $195 -> < $10 room) -> SKIP_ASSET_CAP
    ev_cap = evaluate_side_entry(
        side="YES",
        asset="SOL",
        book=_make_book(0.48, 0.50),
        p_side=0.62,
        current_equity_usd=2000.0,
        cash_usd=1805.0,
        current_asset_exposure_usd=195.0,
        current_total_exposure_usd=195.0,
        cfg=cfg,
    )
    assert not ev_cap.eligible and ev_cap.action == "SKIP_ASSET_CAP"

    # Clean valid entry -> BUY capped at max_trade_usd ($45)
    ev_ok = evaluate_side_entry(
        side="NO",
        asset="BTC",
        book=_make_book(0.48, 0.50),
        p_side=0.62,
        current_equity_usd=2000.0,
        cash_usd=2000.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=0.0,
        cfg=cfg,
    )
    assert ev_ok.eligible and ev_ok.action == "BUY"
    assert ev_ok.size_usd == pytest.approx(45.0)
    assert ev_ok.net_edge is not None and ev_ok.net_edge >= 0.07

    # pick_best_side picks the eligible NO side over ineligible YES side
    ev_bad_yes = evaluate_side_entry(
        side="YES",
        asset="BTC",
        book=_make_book(0.48, 0.50),
        p_side=0.38,
        current_equity_usd=2000.0,
        cash_usd=2000.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=0.0,
        cfg=cfg,
    )
    best = pick_best_side(ev_bad_yes, ev_ok)
    assert best.side == "NO" and best.eligible


def test_two_circuit_resolver_clob_and_gamma() -> None:
    clob_win = {
        "closed": True,
        "tokens": [
            {"token_id": "tok_yes", "outcome": "Yes", "price": 1.0, "winner": True},
            {"token_id": "tok_no", "outcome": "No", "price": 0.0, "winner": False},
        ],
    }
    ok_w, px_w, note_w = resolve_position_from_sources(clob_win, None, "tok_yes", "YES")
    assert ok_w and px_w == 1.0 and "WIN" in note_w

    ok_l, px_l, note_l = resolve_position_from_sources(clob_win, None, "tok_no", "NO")
    assert ok_l and px_l == 0.0 and "LOSS" in note_l

    gamma_win = {
        "closed": True,
        "clobTokenIds": '["tok_yes", "tok_no"]',
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0", "1"]',
    }
    ok_g, px_g, note_g = resolve_position_from_sources(None, gamma_win, "tok_no", "NO")
    assert ok_g and px_g == 1.0 and "WIN" in note_g


@pytest.mark.asyncio
async def test_db_buy_resolve_and_accounting_invariant(tmp_path: Path) -> None:
    db = CryptoDB(tmp_path / "sim_crypto.db")
    await db.connect()
    try:
        await db.init_bot_state("poly_crypto", 2000.0)
        acc0 = await db.check_accounting("poly_crypto")
        assert acc0["accounting_ok"] is True

        # Open 2 positions (BTC + ETH)
        p1_id, cash1 = await db.open_position_and_log_buy(
            bot_id="poly_crypto",
            event_slug="btc-dec18",
            condition_id="0xcond_btc",
            question="Will BTC be above $50,000 on Dec 18?",
            asset="BTC",
            market_type="EXPIRY_ABOVE",
            strike_low=50000.0,
            strike_high=None,
            strike_label="> $50,000",
            end_date="2026-12-18T17:00:00Z",
            spot_at_entry=48000.0,
            forward_at_entry=48050.0,
            iv_at_entry=0.62,
            side="YES",
            token_id="tok_btc_yes",
            shares=88.8889,
            entry_vwap=0.50,
            effective_price=0.50625,
            model_prob=0.60,
            edge_at_entry=0.09375,
            cost_usd=45.0,
            fee_usd=0.5556,
            note="spot=48000;iv=62%",
        )
        assert p1_id > 0
        assert cash1 == pytest.approx(1955.0)

        # Duplicate open position on same condition_id must be rejected
        with pytest.raises(ValueError, match="Open position already exists"):
            await db.open_position_and_log_buy(
                bot_id="poly_crypto",
                event_slug="btc-dec18",
                condition_id="0xcond_btc",
                question="Will BTC be above $50,000 on Dec 18?",
                asset="BTC",
                market_type="EXPIRY_ABOVE",
                strike_low=50000.0,
                strike_high=None,
                strike_label="> $50,000",
                end_date="2026-12-18T17:00:00Z",
                spot_at_entry=48000.0,
                forward_at_entry=48050.0,
                iv_at_entry=0.62,
                side="NO",
                token_id="tok_btc_no",
                shares=40.0,
                entry_vwap=0.50,
                effective_price=0.50625,
                model_prob=0.60,
                edge_at_entry=0.09375,
                cost_usd=20.0,
                fee_usd=0.25,
            )

        p2_id, cash2 = await db.open_position_and_log_buy(
            bot_id="poly_crypto",
            event_slug="eth-dec18",
            condition_id="0xcond_eth",
            question="Will ETH dip to $1,300 before Dec 18?",
            asset="ETH",
            market_type="ONE_TOUCH_DOWN",
            strike_low=1300.0,
            strike_high=None,
            strike_label="↓ $1,300",
            end_date="2026-12-18T17:00:00Z",
            spot_at_entry=1480.0,
            forward_at_entry=1482.0,
            iv_at_entry=0.75,
            side="NO",
            token_id="tok_eth_no",
            shares=40.0,
            entry_vwap=0.74,
            effective_price=0.75,
            model_prob=0.84,
            edge_at_entry=0.09,
            cost_usd=30.0,
            fee_usd=0.37,
            note="spot=1480;iv=75%",
        )
        assert p2_id > p1_id
        assert cash2 == pytest.approx(1925.0)

        acc1 = await db.check_accounting("poly_crypto")
        assert acc1["accounting_ok"] is True

        # Resolve #1 as WIN ($1.00) and #2 as LOSS ($0.00)
        open_pos = await db.get_open_positions("poly_crypto")
        pos_btc = next(p for p in open_pos if p["id"] == p1_id)
        pos_eth = next(p for p in open_pos if p["id"] == p2_id)

        payout1, pnl1, cash_after_1 = await db.resolve_position(
            bot_id="poly_crypto", position=pos_btc, settlement_price=1.0, note="resolved_binary (WIN)"
        )
        assert payout1 == pytest.approx(88.8889)
        assert pnl1 == pytest.approx(43.8889)
        assert cash_after_1 == pytest.approx(1925.0 + 88.8889)

        payout2, pnl2, cash_after_2 = await db.resolve_position(
            bot_id="poly_crypto", position=pos_eth, settlement_price=0.0, note="resolved_binary (LOSS)"
        )
        assert payout2 == pytest.approx(0.0)
        assert pnl2 == pytest.approx(-30.0)
        assert cash_after_2 == pytest.approx(cash_after_1)

        acc_final = await db.check_accounting("poly_crypto")
        assert acc_final["accounting_ok"] is True
        assert acc_final["realized_pnl_usd"] == pytest.approx(13.8889, abs=1e-3)
        assert acc_final["actual_equity_usd"] == pytest.approx(2013.8889, abs=1e-3)
        assert len(await db.get_open_positions("poly_crypto")) == 0
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 7. Audit Upgrade Tests: Put-Skew, ONE_TOUCH Blend, % Sizing, Caps, Take-Profit
# ---------------------------------------------------------------------------


def test_put_skew_smile_slope_and_sigma_rv_cap() -> None:
    from src.pricing_engine import calc_effective_sigma

    # Realistic Deribit Put-Skew: lower strikes have higher IV (d_sigma/dK < 0)
    exp = NOW + timedelta(days=2)
    fwd = 70000.0
    quotes = [
        OptionQuote(expiry_utc=exp, strike=60000.0, mark_iv=0.95, underlying_price=fwd),
        OptionQuote(expiry_utc=exp, strike=65000.0, mark_iv=0.80, underlying_price=fwd),
        OptionQuote(expiry_utc=exp, strike=70000.0, mark_iv=0.65, underlying_price=fwd),
        OptionQuote(expiry_utc=exp, strike=75000.0, mark_iv=0.60, underlying_price=fwd),
        OptionQuote(expiry_utc=exp, strike=80000.0, mark_iv=0.62, underlying_price=fwd),
    ]
    surface = IVSurface.from_quotes(asset="BTC", spot_price=fwd, quotes=quotes, now_utc=NOW)
    t_years = 2.0 / 365.0

    # 1) Direct Breeden-Litzenberger formula check still works when called directly with negative slope
    slope = surface.interpolate_slope(strike=65000.0, t_years=t_years)
    assert slope < 0.0
    raw_below = prob_expiry_below(fwd, 65000.0, t_years, 0.80, d_sigma_dk=0.0)
    skew_below = prob_expiry_below(fwd, 65000.0, t_years, 0.80, d_sigma_dk=slope)
    skew_above = prob_expiry_above(fwd, 65000.0, t_years, 0.80, d_sigma_dk=slope)
    assert skew_below < raw_below
    assert skew_above + skew_below == pytest.approx(1.0, abs=1e-9)

    # 2) Effective sigma formula: sigma = min(IV_ATM, 1.15 * RV_7d); fallback to IV_ATM when RV_7d is None
    assert calc_effective_sigma(0.65, rv_7d=0.45, rv_cap_multiplier=1.15) == pytest.approx(1.15 * 0.45, abs=1e-6)
    assert calc_effective_sigma(0.65, rv_7d=0.62, rv_cap_multiplier=1.15) == pytest.approx(0.65, abs=1e-6)
    assert calc_effective_sigma(0.65, rv_7d=None, rv_cap_multiplier=1.15) == pytest.approx(0.65, abs=1e-6)

    # 3) price_parsed_market on ONE_TOUCH_DOWN & EXPIRY_BELOW uses flat sigma = min(IV_ATM, 1.15 * RV_7d)
    #    (eliminating put-skew wing IV=0.95 inflation!)
    parsed_ot = parse_crypto_market(
        question="Will BTC dip to $60,000 before Dec 15?",
        end_date_raw=_iso_after(48),
        now_utc=NOW,
    ).parsed
    assert parsed_ot is not None
    res_ot_rv = price_parsed_market(parsed_ot, surface, now_utc=NOW, rv_7d=0.45, rv_cap_multiplier=1.15)
    assert res_ot_rv.ok and res_ot_rv.iv_used is not None and res_ot_rv.prob_yes is not None
    assert res_ot_rv.atm_iv_used == pytest.approx(0.65, abs=1e-4)
    assert res_ot_rv.barrier_iv_raw == pytest.approx(0.95, abs=1e-4)
    assert res_ot_rv.rv_7d_used == pytest.approx(0.45, abs=1e-4)
    assert res_ot_rv.iv_used == pytest.approx(0.5175, abs=1e-4)
    assert res_ot_rv.prob_yes == pytest.approx(prob_one_touch_down(fwd, 60000.0, t_years, 0.5175), abs=1e-6)
    assert res_ot_rv.prob_yes < prob_one_touch_down(fwd, 60000.0, t_years, 0.65)

    # Fallback to IV_ATM (0.65) when RV_7d feed is unavailable (still NOT wing IV 0.95)
    res_ot_fallback = price_parsed_market(parsed_ot, surface, now_utc=NOW, rv_7d=None)
    assert res_ot_fallback.ok and res_ot_fallback.iv_used == pytest.approx(0.65, abs=1e-4)
    assert res_ot_fallback.rv_7d_used is None

    # 4) Forward basis adjustment (P2-6): F *= binance_spot / deribit_spot + max_feed_divergence = 0.005 guard
    parsed_exp = parse_crypto_market(
        question="Will BTC close below $65,000 on Dec 15?",
        end_date_raw=_iso_after(48),
        now_utc=NOW,
    ).parsed
    assert parsed_exp is not None
    res_basis = price_parsed_market(
        parsed_exp,
        surface,
        now_utc=NOW,
        rv_7d=0.60,
        binance_spot=70210.0,  # +0.30% basis (within 0.50% guard)
        deribit_spot=70000.0,
        max_feed_divergence_pct=0.005,
    )
    assert res_basis.ok and res_basis.forward_used is not None and res_basis.forward_raw is not None
    assert res_basis.basis_ratio == pytest.approx(70210.0 / 70000.0, abs=1e-6)
    assert res_basis.forward_used == pytest.approx(res_basis.forward_raw * (70210.0 / 70000.0), abs=1e-3)
    # Higher forward lowers P(S_T <= 65000)
    res_no_basis = price_parsed_market(parsed_exp, surface, now_utc=NOW, rv_7d=0.60)
    assert res_no_basis.ok and res_no_basis.prob_yes is not None and res_basis.prob_yes is not None
    assert res_basis.prob_yes < res_no_basis.prob_yes

    # Divergence > 0.50% -> hard SKIP_FEED_DIVERGENCE
    res_div = price_parsed_market(
        parsed_exp,
        surface,
        now_utc=NOW,
        rv_7d=0.60,
        binance_spot=70500.0,  # +0.71% > 0.50%
        deribit_spot=70000.0,
        max_feed_divergence_pct=0.005,
    )
    assert not res_div.ok
    assert res_div.skip_action == "SKIP_FEED_DIVERGENCE"


def test_crypto_percent_sizing_directional_cap_and_horizon_3d() -> None:
    from src.config import load_config
    from src.sizing import classify_position_direction, resolve_crypto_sizing_limits

    # Verify production config.json parameters
    cfg_prod = load_config(Path(__file__).resolve().parent.parent / "config.json")
    assert cfg_prod.sizing_mode == "percent"
    assert cfg_prod.min_position_pct == pytest.approx(0.01)
    assert cfg_prod.max_position_pct == pytest.approx(0.03)
    assert cfg_prod.min_order_usd == pytest.approx(5.0)
    assert cfg_prod.hard_max_order_usd is None
    assert cfg_prod.max_total_exposure_pct == pytest.approx(0.50)
    assert cfg_prod.max_days_to_expiry == pytest.approx(3.0)
    assert cfg_prod.max_open_positions_per_asset_expiry == 1
    assert cfg_prod.max_directional_exposure_share == pytest.approx(0.65)
    assert cfg_prod.mtm_drawdown_stop_pct == pytest.approx(0.18)

    # Horizon 3.0d: 4-day market rejected, 2.5-day market accepted
    r_4d = parse_crypto_market(
        question="Will BTC be above $80,000 on Dec 17?",
        end_date_raw=_iso_after(96),
        now_utc=NOW,
        max_days_to_expiry=cfg_prod.max_days_to_expiry,
    )
    assert not r_4d.ok and r_4d.skip_action == "SKIP_HORIZON"
    r_2d = parse_crypto_market(
        question="Will BTC be above $80,000 on Dec 15?",
        end_date_raw=_iso_after(60),
        now_utc=NOW,
        max_days_to_expiry=cfg_prod.max_days_to_expiry,
    )
    assert r_2d.ok

    # Dynamic % sizing across $200, $400, $1000, $2000, $5000 with NO upper USD ceiling
    cfg = CryptoBotConfig(
        sizing_mode="percent",
        min_position_pct=0.01,
        max_position_pct=0.03,
        min_order_usd=5.0,
        min_order_max_equity_pct=0.05,
        hard_max_order_usd=None,
        kelly_fraction=0.50,
        min_book_liquidity_usd=50.0,
    )
    deep_book = _make_book(0.48, 0.50, size_shares=20000.0)
    for eq, exp_max in [(200.0, 6.0), (400.0, 12.0), (1000.0, 30.0), (2000.0, 60.0), (5000.0, 150.0)]:
        lim = resolve_crypto_sizing_limits(asset="BTC", current_equity_usd=eq, cfg=cfg)
        assert lim.ok
        assert lim.max_trade_usd == pytest.approx(exp_max)
        ev = evaluate_side_entry(
            side="YES",
            asset="BTC",
            book=deep_book,
            p_side=0.70,
            current_equity_usd=eq,
            cash_usd=eq,
            current_asset_exposure_usd=0.0,
            current_total_exposure_usd=0.0,
            cfg=cfg,
            market_type="EXPIRY_ABOVE",
            current_direction_exposure_usd=0.0,
        )
        assert ev.eligible, ev.reason
        assert ev.size_usd == pytest.approx(exp_max)

    # Guard: $5.00 > 5% of $90 ($4.50) -> rejected
    lim_90 = resolve_crypto_sizing_limits(asset="BTC", current_equity_usd=90.0, cfg=cfg)
    assert not lim_90.ok

    # Directional delta cap (<= 65% of max_total_exposure = 65% of $1000 = $650 across BTC+ETH+SOL)
    assert classify_position_direction("ONE_TOUCH_DOWN", "YES") == "BEARISH"
    assert classify_position_direction("EXPIRY_BELOW", "YES") == "BEARISH"
    assert classify_position_direction("EXPIRY_ABOVE", "NO") == "BEARISH"
    assert classify_position_direction("EXPIRY_ABOVE", "YES") == "BULLISH"

    ev_bear_blocked = evaluate_side_entry(
        side="YES",
        asset="SOL",
        book=deep_book,
        p_side=0.70,
        current_equity_usd=2000.0,
        cash_usd=1350.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=650.0,
        cfg=cfg,
        market_type="ONE_TOUCH_DOWN",
        current_direction_exposure_usd=650.0,
    )
    assert not ev_bear_blocked.eligible
    assert ev_bear_blocked.action == "SKIP_DIRECTION_CAP"

    # Opposite BULLISH direction still allowed even when BEARISH cap is full
    ev_bull_ok = evaluate_side_entry(
        side="YES",
        asset="SOL",
        book=deep_book,
        p_side=0.70,
        current_equity_usd=2000.0,
        cash_usd=1350.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=650.0,
        cfg=cfg,
        market_type="EXPIRY_ABOVE",
        current_direction_exposure_usd=0.0,
    )
    assert ev_bull_ok.eligible, ev_bull_ok.reason


@pytest.mark.asyncio
async def test_crypto_strike_cap_and_model_take_profit_accounting_ok(tmp_path: Path) -> None:
    from bot_poly_crypto import PolyCryptoBot
    from src.deribit_client import AssetMarketData
    from src.market_parser import ParsedCryptoMarket

    cfg = CryptoBotConfig(
        bot_id="poly_crypto",
        initial_balance_usd=2000.0,
        db_path=tmp_path / "sim_crypto.db",
        sizing_mode="percent",
        max_open_positions_per_asset_expiry=1,
        take_profit_edge_buffer=0.02,
        take_profit_one_touch_min_hours=24.0,
        fee_schedule_rate=0.01,
        fee_schedule_exponent=1.0,
    )
    bot = PolyCryptoBot(cfg)
    await bot.db.connect()
    try:
        await bot.db.init_bot_state("poly_crypto", 2000.0)

        now = datetime.now(timezone.utc)
        end_36h = (now + timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_12h = (now + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        exp_dt = now + timedelta(hours=36)

        def _make_ad(asset: str, spot: float, iv: float) -> AssetMarketData:
            quotes = [
                OptionQuote(expiry_utc=exp_dt, strike=spot * 0.85, mark_iv=iv, underlying_price=spot),
                OptionQuote(expiry_utc=exp_dt, strike=spot, mark_iv=iv, underlying_price=spot),
                OptionQuote(expiry_utc=exp_dt, strike=spot * 1.15, mark_iv=iv, underlying_price=spot),
            ]
            surf = IVSurface.from_quotes(asset=asset, spot_price=spot, quotes=quotes, now_utc=now)
            return AssetMarketData(
                asset=asset,
                deribit_spot=spot,
                binance_spot=spot,
                divergence_pct=0.0,
                feed_ok=True,
                feed_note="ok",
                surface=surf,
                options_count=3,
                expiries_count=1,
                atm_iv_7d=iv,
                rv_7d=iv,
                rv_source="binance_1h",
            )

        # Open 4 positions to test model-based TP exhaustively:
        # 1) BTC EXPIRY_ABOVE >$70k with spot=$70k -> p_model_now ~ 0.49; entry=0.30; bid=0.68 ->
        #    net_bid ~ 0.6778 >= 0.51 AND profitable -> MUST trigger Model TP!
        # 2) ETH EXPIRY_ABOVE >$1,950 with spot=$2,200, iv=0.40 -> p_model_now ~ 0.93+; entry=0.85; bid=0.88 ->
        #    net_bid ~ 0.8789 < p_model_now + 0.02 (~0.95) -> MUST NOT close (fixes old 0.85 hard-floor bug!)
        # 3) SOL ONE_TOUCH_DOWN <= 24h left (12h) -> MUST NOT trigger early TP
        # 4) BTC EXPIRY_ABOVE >$75k with spot=$70k -> p_model_now ~ 0.08; entry=0.60; bid=0.40 ->
        #    net_bid >= p_now+0.02, BUT net_payout < cost_usd (at a loss) -> MUST NOT trigger TP!
        p1, _ = await bot.db.open_position_and_log_buy(
            bot_id="poly_crypto", event_slug="btc-1", condition_id="cid_btc_1",
            question="Will BTC be above $70k?", asset="BTC", market_type="EXPIRY_ABOVE",
            strike_low=70000.0, strike_high=None, strike_label=">$70k", end_date=end_36h,
            spot_at_entry=68000.0, forward_at_entry=68000.0, iv_at_entry=0.55,
            side="YES", token_id="tok_btc_tp", shares=100.0, entry_vwap=0.30,
            effective_price=0.3021, model_prob=0.42, edge_at_entry=0.118,
            cost_usd=30.21, fee_usd=0.21,
        )
        p2, _ = await bot.db.open_position_and_log_buy(
            bot_id="poly_crypto", event_slug="eth-1", condition_id="cid_eth_1",
            question="Will ETH be above $2,000?", asset="ETH", market_type="EXPIRY_ABOVE",
            strike_low=2000.0, strike_high=None, strike_label=">$2,000", end_date=end_36h,
            spot_at_entry=2200.0, forward_at_entry=2200.0, iv_at_entry=0.55,
            side="YES", token_id="tok_eth_hold_high_prob", shares=50.0, entry_vwap=0.85,
            effective_price=0.8513, model_prob=0.93, edge_at_entry=0.078,
            cost_usd=42.56, fee_usd=0.06,
        )
        p3, _ = await bot.db.open_position_and_log_buy(
            bot_id="poly_crypto", event_slug="sol-1", condition_id="cid_sol_1",
            question="Will SOL dip to $100?", asset="SOL", market_type="ONE_TOUCH_DOWN",
            strike_low=100.0, strike_high=None, strike_label="↓$100", end_date=end_12h,
            spot_at_entry=110.0, forward_at_entry=110.2, iv_at_entry=0.80,
            side="YES", token_id="tok_sol_hold_12h", shares=60.0, entry_vwap=0.30,
            effective_price=0.3021, model_prob=0.42, edge_at_entry=0.118,
            cost_usd=18.13, fee_usd=0.13,
        )
        p4, _ = await bot.db.open_position_and_log_buy(
            bot_id="poly_crypto", event_slug="btc-2", condition_id="cid_btc_2",
            question="Will BTC be above $75k?", asset="BTC", market_type="EXPIRY_ABOVE",
            strike_low=75000.0, strike_high=None, strike_label=">$75k", end_date=end_36h,
            spot_at_entry=74000.0, forward_at_entry=74000.0, iv_at_entry=0.55,
            side="YES", token_id="tok_btc_loss_hold", shares=50.0, entry_vwap=0.60,
            effective_price=0.6024, model_prob=0.68, edge_at_entry=0.078,
            cost_usd=30.12, fee_usd=0.12,
        )

        # Verify risk maps detect BTC, ETH, SOL
        open_pos = await bot.db.get_open_positions("poly_crypto")
        _, ae_counts, dir_exp = bot._build_open_risk_maps(open_pos)
        assert ae_counts[("BTC", end_36h[:10])] == 2
        assert ae_counts[("ETH", end_36h[:10])] == 1
        assert dir_exp["BULLISH"] == pytest.approx(30.21 + 42.56 + 30.12)
        assert dir_exp["BEARISH"] == pytest.approx(18.13)

        # Verify ETH p_model_now is ~0.93+ so bid=0.88 MUST NOT close it
        eth_ad = _make_ad("ETH", 2200.0, 0.90)  # strike 2000, spot 2200, T=36h, sigma=0.90 -> p_model_now ~ 0.945
        btc_ad = _make_ad("BTC", 70000.0, 0.55)
        sol_ad = _make_ad("SOL", 115.0, 0.65)
        parsed_eth_check = ParsedCryptoMarket(
            asset="ETH",
            market_type=MarketType.EXPIRY_ABOVE,
            strike_low=2000.0,
            strike_high=None,
            strike_label=">$2,000",
            end_date_utc=exp_dt,
            hours_to_expiry=36.0,
        )
        eth_pr = price_parsed_market(parsed_eth_check, eth_ad.surface, now_utc=now, rv_7d=0.90)
        assert eth_pr.ok and eth_pr.prob_yes is not None and 0.90 <= eth_pr.prob_yes <= 0.96

        class _FakeMarketDataTP:
            async def fetch_asset_market_data(self, asset: str, **_kwargs):
                return {"BTC": btc_ad, "ETH": eth_ad, "SOL": sol_ad}[asset]

        class _FakePolyTP:
            async def get_clob_market(self, _cid: str):
                return {"closed": False, "tokens": []}

            async def get_gamma_market_for_resolution(self, _cid: str):
                return {"closed": False}

            async def get_orderbook(self, tid: str):
                if tid == "tok_btc_tp":
                    return _make_book(0.68, 0.70, size_shares=500.0)
                if tid == "tok_eth_hold_high_prob":
                    return _make_book(0.88, 0.90, size_shares=500.0)
                if tid == "tok_sol_hold_12h":
                    return _make_book(0.95, 0.97, size_shares=500.0)
                if tid == "tok_btc_loss_hold":
                    return _make_book(0.40, 0.42, size_shares=500.0)
                return _make_book(0.50, 0.52, size_shares=500.0)

        bot.market_data = _FakeMarketDataTP()  # type: ignore[assignment]
        bot.poly = _FakePolyTP()  # type: ignore[assignment]
        closed_cnt = await bot.run_resolve_check_once()
        # ONLY p1 (BTC >$70k where net_bid=0.678 >= p_now+0.02 and profitable) should close!
        assert closed_cnt == 1

        remaining_open = await bot.db.get_open_positions("poly_crypto")
        assert sorted(p["id"] for p in remaining_open) == sorted([p2, p3, p4])

        # Strict double-entry accounting MUST stay accounting_ok == True after Model Take-Profit!
        acc = await bot.db.check_accounting("poly_crypto")
        assert acc["accounting_ok"] is True
        assert acc["realized_pnl_usd"] > 0.0
        assert await bot.db.get_meta("poly_crypto", "accounting_ok") == "1"
    finally:
        await bot.db.close()


def test_crypto_dynamic_direction_cap_and_clob_v2_fee_math() -> None:
    from src.deribit_client import compute_realized_volatility
    from src.orderbook import calc_crypto_fee_per_share, simulate_buy_vwap, simulate_sell_vwap

    # 1) Real CLOB V2 crypto fee: 0.01 * p * (1 - p) per share on BUY and SELL
    assert calc_crypto_fee_per_share(0.50, rate=0.01, exponent=1.0) == pytest.approx(0.0025, abs=1e-9)
    assert calc_crypto_fee_per_share(0.80, rate=0.01, exponent=1.0) == pytest.approx(0.0016, abs=1e-9)
    book_50 = _make_book(0.48, 0.50, size_shares=1000.0)
    buy_v2 = simulate_buy_vwap(book_50, size_usd=100.0, fee_schedule_rate=0.01, fee_schedule_exponent=1.0)
    assert buy_v2.ok and buy_v2.effective_price is not None and buy_v2.vwap is not None
    # At p=0.50: cost per share = 0.50 + 0.0025 = 0.5025 (4-5x lower fee than old flat 1.25%!)
    assert buy_v2.effective_price == pytest.approx(0.5025, abs=1e-6)
    assert buy_v2.trade_usd + buy_v2.fee_usd == pytest.approx(100.0, abs=1e-6)
    assert buy_v2.fee_usd == pytest.approx(buy_v2.shares * 0.0025, abs=1e-6)

    sell_v2 = simulate_sell_vwap(book_50, shares=100.0, fee_schedule_rate=0.01, fee_schedule_exponent=1.0)
    assert sell_v2.ok
    # Best bid 0.48 -> fee = 0.01 * 0.48 * 0.52 * 100 = $0.2496
    assert sell_v2.fee_usd == pytest.approx(0.01 * 0.48 * 0.52 * 100.0, abs=1e-6)
    assert sell_v2.net_payout_usd == pytest.approx(48.0 - sell_v2.fee_usd, abs=1e-6)

    # 2) Dynamic directional cap from CURRENT exposure once >= 3 open positions exist
    cfg = CryptoBotConfig(
        sizing_mode="percent",
        min_position_pct=0.01,
        max_position_pct=0.03,
        min_order_usd=5.0,
        max_total_exposure_pct=0.50,
        max_directional_exposure_share=0.65,
        directional_cap_min_positions=3,
        kelly_fraction=0.50,
        min_book_liquidity_usd=50.0,
        fee_schedule_rate=0.01,
        fee_schedule_exponent=1.0,
    )
    deep_book = _make_book(0.48, 0.50, size_shares=20000.0)

    # Only 2 open BEARISH positions ($60/$60) -> dynamic cap NOT active yet -> 3rd BEARISH allowed
    ev_2open = evaluate_side_entry(
        side="YES",
        asset="ETH",
        book=deep_book,
        p_side=0.70,
        current_equity_usd=2000.0,
        cash_usd=1940.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=60.0,
        cfg=cfg,
        market_type="ONE_TOUCH_DOWN",
        current_direction_exposure_usd=60.0,
        current_open_positions_count=2,
    )
    assert ev_2open.eligible, ev_2open.reason

    # 3 open BEARISH positions ($90/$90 = 100% BEARISH, way below old $650 abs cap!) ->
    # 4th BEARISH MUST be rejected with SKIP_DIRECTION_CAP!
    ev_3open_bear = evaluate_side_entry(
        side="YES",
        asset="SOL",
        book=deep_book,
        p_side=0.70,
        current_equity_usd=2000.0,
        cash_usd=1910.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=90.0,
        cfg=cfg,
        market_type="ONE_TOUCH_DOWN",
        current_direction_exposure_usd=90.0,
        current_open_positions_count=3,
    )
    assert not ev_3open_bear.eligible
    assert ev_3open_bear.action == "SKIP_DIRECTION_CAP"
    assert "BEARISH_share" in ev_3open_bear.reason

    # Opposite BULLISH trade is ALLOWED even when 3 open BEARISH positions exist!
    ev_3open_bull = evaluate_side_entry(
        side="YES",
        asset="SOL",
        book=deep_book,
        p_side=0.70,
        current_equity_usd=2000.0,
        cash_usd=1910.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=90.0,
        cfg=cfg,
        market_type="EXPIRY_ABOVE",
        current_direction_exposure_usd=0.0,
        current_open_positions_count=3,
    )
    assert ev_3open_bull.eligible, ev_3open_bull.reason

    # Balanced 3 open positions: $60 BEARISH + $60 BULLISH (total $120) ->
    # max new BEARISH = (0.65 * 120 - 60) / 0.35 = $51.42 (clamped below $60 max_trade_usd)
    ev_3open_clamped = evaluate_side_entry(
        side="YES",
        asset="SOL",
        book=deep_book,
        p_side=0.70,
        current_equity_usd=2000.0,
        cash_usd=1880.0,
        current_asset_exposure_usd=0.0,
        current_total_exposure_usd=120.0,
        cfg=cfg,
        market_type="ONE_TOUCH_DOWN",
        current_direction_exposure_usd=60.0,
        current_open_positions_count=3,
    )
    assert ev_3open_clamped.eligible
    assert ev_3open_clamped.size_usd == pytest.approx(51.42, abs=0.02)
    assert (60.0 + ev_3open_clamped.size_usd) / (120.0 + ev_3open_clamped.size_usd) <= 0.65 + 1e-6

    # 3) RV_7d calculation from synthetic hourly closes with exact +-1% alternating log returns
    closes = [100.0]
    for i in range(168):
        step = math.exp(0.01 if i % 2 == 0 else -0.01)
        closes.append(closes[-1] * step)
    rv = compute_realized_volatility(closes, bar_seconds=3600.0, min_returns=72)
    assert rv is not None
    # Sample std of +-0.01 is ~0.01003; annualized * sqrt(8760) ~ 0.939
    assert 0.90 < rv < 0.98
    assert compute_realized_volatility(closes[:10], bar_seconds=3600.0, min_returns=72) is None


@pytest.mark.asyncio
async def test_deribit_maintenance_skips_without_kill_switch_and_resume_resets_counter(tmp_path: Path) -> None:
    from bot_poly_crypto import PolyCryptoBot
    from src.deribit_client import DeribitMaintenanceError, MarketDataError, is_deribit_maintenance_response

    assert is_deribit_maintenance_response(
        503, '{"jsonrpc":"2.0","error":{"message":"system_maintenance","code":11051}}'
    )
    assert not is_deribit_maintenance_response(500, '{"error":"internal_server_error"}')

    cfg = CryptoBotConfig(
        bot_id="poly_crypto",
        initial_balance_usd=2000.0,
        db_path=tmp_path / "sim_crypto_maint.db",
    )
    bot = PolyCryptoBot(cfg)
    await bot.db.connect()
    try:
        await bot.db.init_bot_state("poly_crypto", 2000.0)

        class _MaintenanceMarketData:
            async def fetch_asset_market_data(self, asset: str, **_kwargs):
                raise DeribitMaintenanceError(f"system_maintenance 11051 for {asset}")

        bot.market_data = _MaintenanceMarketData()  # type: ignore[assignment]

        # 6 consecutive maintenance cycles MUST skip cleanly without incrementing API errors or tripping Kill-Switch
        for _ in range(6):
            summary = await bot.run_scan_cycle_once(dry_run=False)
            assert summary.get("skipped_maintenance") is True
        assert bot._consecutive_api_errors == 0
        state = await bot.db.get_bot_state("poly_crypto")
        assert state is not None and bool(state["is_active"]) is True

        # Non-maintenance hard errors STILL trip Kill-Switch after 5 consecutive failures
        class _HardFailMarketData:
            async def fetch_asset_market_data(self, asset: str, **_kwargs):
                raise MarketDataError(f"HTTP 500 internal error for {asset}")

        bot.market_data = _HardFailMarketData()  # type: ignore[assignment]
        for _ in range(5):
            with pytest.raises(MarketDataError):
                await bot.run_scan_cycle_once(dry_run=False)
            await bot._record_api_error("scan_error: hard_500")

        paused = await bot.db.get_bot_state("poly_crypto")
        assert paused is not None and bool(paused["is_active"]) is False
        assert "api_errors" in str(paused["pause_reason"])
        # Error counter MUST reset to 0 after Kill-Switch fires so external resume works cleanly
        assert bot._consecutive_api_errors == 0

        # Simulate external resume via Dashboard/TG Hub -> next kill_switch check MUST NOT re-pause
        await bot.db.set_bot_active("poly_crypto", True, None)
        await bot.run_kill_switch_check_once()
        resumed = await bot.db.get_bot_state("poly_crypto")
        assert resumed is not None and bool(resumed["is_active"]) is True
    finally:
        await bot.db.close()


@pytest.mark.asyncio
async def test_deribit_binance_rv_7d_cache_and_fallback() -> None:
    import httpx
    from src.deribit_client import DeribitBinanceClient

    # Build 170 1h klines with alternating +-0.6% hourly returns
    closes: list[float] = [70000.0]
    for i in range(169):
        closes.append(closes[-1] * math.exp(0.006 if i % 2 == 0 else -0.006))
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    klines_payload = [
        [now_ms - (170 - i) * 3600 * 1000, "0", "0", "0", f"{c:.2f}", "10", now_ms - (169 - i) * 3600 * 1000]
        for i, c in enumerate(closes)
    ]

    mode = {"binance": "ok", "deribit": "ok"}
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "api.binance.com/api/v3/klines" in url:
            if mode["binance"] == "ok":
                return httpx.Response(200, json=klines_payload)
            return httpx.Response(503, text="binance_down")
        if "get_tradingview_chart_data" in url:
            if mode["deribit"] == "ok":
                return httpx.Response(200, json={"result": {"close": closes}})
            return httpx.Response(503, text="deribit_down")
        return httpx.Response(404)

    client = DeribitBinanceClient(rv_cache_ttl_seconds=900.0, max_retries=0)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        # 1) Primary Binance 1h klines succeeds and caches result
        rv1, src1 = await client.get_realized_volatility_7d("BTC")
        assert rv1 is not None and 0.50 < rv1 < 0.65
        assert src1 == "binance_1h"
        n_calls_1 = len(calls)

        # Second call hits TTL cache without additional network request
        rv2, src2 = await client.get_realized_volatility_7d("BTC")
        assert rv2 == pytest.approx(rv1)
        assert src2 == "binance_1h"
        assert len(calls) == n_calls_1

        # 2) Binance fails -> Deribit 1h perpetual fallback works
        mode["binance"] = "fail"
        rv3, src3 = await client.get_realized_volatility_7d("ETH", force_refresh=True)
        assert rv3 is not None and 0.50 < rv3 < 0.65
        assert src3 == "deribit_1h"

        # 3) Both feeds fail -> clean fallback_iv_atm (rv_7d=None)
        mode["deribit"] = "fail"
        rv4, src4 = await client.get_realized_volatility_7d("SOL", force_refresh=True)
        assert rv4 is None
        assert src4 == "fallback_iv_atm"
    finally:
        await client.close()
