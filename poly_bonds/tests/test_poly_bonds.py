"""Comprehensive unit & integration tests for sim_poly_bonds (Stage 2, Paper Mode)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from src.bond_verifier import (
    BondVerificationResult,
    VertexBondError,
    VertexBondVerifier,
    parse_bond_verdict_json,
)
from src.config import BondsConfig, VertexBondConfig
from src.db import BondsDB
from src.engine import BondsEngine, compute_position_budget_cap
from src.orderbook import (
    compute_taker_fee_usd,
    extract_fee_schedule,
    simulate_buy_bond,
    taker_fee_per_dollar_stake,
)
from src.prefilter import check_book_dispute_signals, extract_bond_candidates

NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)


def _book(asks: list[tuple[float, float]], bids: list[tuple[float, float]] | None = None) -> dict[str, Any]:
    return {
        "asks": [{"price": str(p), "size": str(s)} for p, s in asks],
        "bids": [{"price": str(p), "size": str(s)} for p, s in (bids if bids is not None else [])],
    }


def _make_gamma_market(
    cid: str,
    *,
    question: str = "Did Federal Reserve hold rates steady at Dec 2026 FOMC?",
    description: str = "Resolves YES based on official Federal Reserve FOMC press release.",
    yes_price: float = 0.97,
    no_price: float = 0.03,
    volume: float = 250000.0,
    hours_from_now: float = -4.0,
    uma_status: str = "",
    fees_enabled: bool = True,
    fee_rate: float = 0.01,
    fee_exp: float = 1.0,
    event_slug: str = "fomc-dec-2026",
) -> dict[str, Any]:
    end_iso = (NOW + timedelta(hours=hours_from_now)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "conditionId": cid,
        "slug": f"mkt-{cid}",
        "events": [{"slug": event_slug}],
        "question": question,
        "description": description,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": f'["{yes_price}", "{no_price}"]',
        "clobTokenIds": f'["{cid}_yes", "{cid}_no"]',
        "volumeNum": volume,
        "endDate": end_iso,
        "umaResolutionStatus": uma_status,
        "active": True,
        "closed": False,
        "acceptingOrders": True,
        "enableOrderBook": True,
        "feesEnabled": fees_enabled,
        "feeSchedule": {"rate": fee_rate, "exponent": fee_exp} if fees_enabled else None,
    }


class _FakeBondsAPI:
    def __init__(
        self,
        markets: list[dict[str, Any]],
        book_snapshots: list[dict[str, dict[str, Any]]],
        *,
        clob_markets: dict[str, dict[str, Any]] | None = None,
        gamma_by_cid: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.markets = markets
        self.book_snapshots = book_snapshots
        self.clob_markets = clob_markets or {}
        self.gamma_by_cid = gamma_by_cid or {}
        self.book_call_idx = 0
        self.http_429_count = 0

    async def fetch_candidate_markets(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.markets)

    async def get_orderbooks_batch(self, token_ids: list[str], **kwargs: Any) -> dict[str, dict[str, Any]]:
        idx = min(self.book_call_idx, len(self.book_snapshots) - 1)
        self.book_call_idx += 1
        snap = self.book_snapshots[idx]
        return {tid: snap[tid] for tid in token_ids if tid in snap}

    async def get_clob_market(self, condition_id: str) -> dict[str, Any] | None:
        return self.clob_markets.get(condition_id)

    async def get_gamma_market_by_condition(self, condition_id: str) -> dict[str, Any] | None:
        return self.gamma_by_cid.get(condition_id)


# ---------------------------------------------------------------------------
# 1. Price Window [0.94..0.992], Multi-Level VWAP & Real Gamma feeSchedule
# ---------------------------------------------------------------------------


def test_price_window_multilevel_vwap_and_real_gamma_fee_schedule() -> None:
    # Zero-fee market (`feesEnabled=False`) -> (0.0, 1.0)
    assert extract_fee_schedule({"feesEnabled": False, "feeSchedule": {"rate": 0.05, "exponent": 1}}) == (0.0, 1.0)
    assert extract_fee_schedule({"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}}) == (0.05, 1.0)

    # At p=0.97, rate=0.05, exp=1: taker fee per $1 stake == rate * (1 - p) == 0.0015 (0.15%, tiny near $1!)
    fee_per_dollar = taker_fee_per_dollar_stake(0.97, fee_rate=0.05, fee_exponent=1.0)
    assert abs(fee_per_dollar - 0.0015) < 1e-9
    # Verify exact parity with share-based formula: 1/0.97 shares * rate * (0.97 * 0.03)
    fee_via_shares = compute_taker_fee_usd(1.0 / 0.97, 0.97, fee_rate=0.05, fee_exponent=1.0)
    assert abs(fee_via_shares - fee_per_dollar) < 1e-9

    # Multi-level CLOB asks walk: 50 shares @ 0.965 + 200 shares @ 0.975, bids @ 0.960 (spread 0.005 <= 0.03)
    book = _book(asks=[(0.965, 50.0), (0.975, 200.0)], bids=[(0.960, 200.0)])
    q = simulate_buy_bond(
        book,
        target_budget_usd=80.0,
        min_position_usd=15.0,
        min_price=0.94,
        max_price=0.992,
        min_net_roi=0.008,
        max_spread=0.03,
        depth_buffer_multiplier=1.5,
        fee_rate=0.05,
        fee_exponent=1.0,
    )
    assert q.ok is True
    assert q.levels_consumed == 2
    assert 0.965 < q.entry_vwap < 0.975
    assert q.fee_usd > 0.0
    assert abs(q.total_cost_usd - (q.gross_usd + q.fee_usd)) < 0.005
    assert q.net_roi >= 0.025  # ~3% net ROI well above 0.8%

    # Rejects price < 0.94 and > 0.992
    q_low = simulate_buy_bond(_book(asks=[(0.92, 500.0)], bids=[(0.91, 500.0)]), target_budget_usd=80.0)
    assert q_low.ok is False and q_low.reject_reason == "SKIP_PRICE_WINDOW"

    q_high = simulate_buy_bond(_book(asks=[(0.994, 500.0)], bids=[(0.991, 500.0)]), target_budget_usd=80.0)
    assert q_high.ok is False and q_high.reject_reason == "SKIP_PRICE_WINDOW"

    # Rejects Net ROI < 0.8% after real taker fee (e.g. ask 0.992 + 5% rate -> fee pushes cost > 0.9924 -> ROI < 0.77%)
    q_low_roi = simulate_buy_bond(
        _book(asks=[(0.992, 500.0)], bids=[(0.990, 500.0)]),
        target_budget_usd=80.0,
        fee_rate=0.05,
        fee_exponent=1.0,
    )
    assert q_low_roi.ok is False and q_low_roi.reject_reason == "SKIP_NET_ROI"

    # Rejects thin orderbook below 1.5x depth buffer for minimum $15 entry
    q_thin = simulate_buy_bond(
        _book(asks=[(0.97, 20.0)], bids=[(0.96, 100.0)]),  # $19.40 depth / 1.5 = $12.93 < $15 min
        target_budget_usd=80.0,
        min_position_usd=15.0,
        depth_buffer_multiplier=1.5,
    )
    assert q_thin.ok is False and q_thin.reject_reason == "SKIP_LIQUIDITY"


# ---------------------------------------------------------------------------
# 2. Anti-Dispute Prefilter (`disputed`, wide spread > $0.03, opp_bid > $0.08)
# ---------------------------------------------------------------------------


def test_anti_dispute_prefilter_rejects_disputed_wide_spread_and_opposite_bid() -> None:
    markets = [
        _make_gamma_market("0xdisputed", uma_status="disputed", yes_price=0.97, volume=500000.0),
        _make_gamma_market("0xproposed", uma_status="proposed", yes_price=0.975, hours_from_now=200.0, volume=100000.0),
        _make_gamma_market("0xpast_end", uma_status="", yes_price=0.965, hours_from_now=-6.0, volume=200000.0),
        _make_gamma_market("0xnear72h", uma_status="", yes_price=0.955, hours_from_now=48.0, volume=150000.0),
        _make_gamma_market("0xfar_away", uma_status="", yes_price=0.96, hours_from_now=240.0, volume=500000.0),
        _make_gamma_market("0xlow_vol", uma_status="", yes_price=0.97, hours_from_now=-2.0, volume=5000.0),
    ]
    cands, disputes = extract_bond_candidates(markets, now_utc=NOW)
    assert [d.condition_id for d in disputes] == ["0xdisputed"]
    cand_ids = [c.condition_id for c in cands]
    assert "0xdisputed" not in cand_ids
    assert "0xfar_away" not in cand_ids
    assert "0xlow_vol" not in cand_ids
    # Tier 1 (`proposed` + recent `past_end`) must precede Tier 2 (`near72h`)
    assert set(cand_ids) == {"0xproposed", "0xpast_end", "0xnear72h"}
    assert cand_ids[-1] == "0xnear72h"

    # Wide spread (> $0.03) -> SKIP_DISPUTE_RISK
    ok_spr, reason_spr = check_book_dispute_signals(
        _book(asks=[(0.97, 300.0)], bids=[(0.93, 300.0)]),
        _book(asks=[(0.07, 300.0)], bids=[(0.02, 300.0)]),
    )
    assert ok_spr is False and "wide_spread" in (reason_spr or "")

    # Suspicious opposite side demand (opposite_best_bid > $0.08) -> SKIP_DISPUTE_RISK
    ok_opp, reason_opp = check_book_dispute_signals(
        _book(asks=[(0.97, 300.0)], bids=[(0.96, 300.0)]),
        _book(asks=[(0.14, 300.0)], bids=[(0.11, 300.0)]),
    )
    assert ok_opp is False and "opposite_best_bid" in (reason_opp or "")

    # Clean book passes
    ok_clean, reason_clean = check_book_dispute_signals(
        _book(asks=[(0.97, 300.0)], bids=[(0.96, 300.0)]),
        _book(asks=[(0.04, 300.0)], bids=[(0.02, 300.0)]),
    )
    assert ok_clean is True and reason_clean is None


# ---------------------------------------------------------------------------
# 3. Vertex AI Verifier Approval Threshold, Cache TTL & Malformed JSON Handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bond_verifier_approval_rules_caching_and_malformed_json_not_cached(tmp_path: Path) -> None:
    # Strict approval rule checks
    ok_v = BondVerificationResult(
        fact_confirmed=True,
        confirmed_outcome="YES",
        dispute_risk="LOW",
        confidence=0.99,
        source_url="https://federalreserve.gov/release",
        expected_settlement_hours=6.0,
        reason="Official FOMC statement published.",
        model_name="gemini-3-flash-preview",
        used_grounding=True,
    )
    assert ok_v.is_approved("YES", min_confidence=0.98) is True
    assert ok_v.is_approved("NO", min_confidence=0.98) is False

    # Confidence 0.97 < 0.98 -> REJECTED
    low_conf = parse_bond_verdict_json(
        '{"fact_confirmed":true,"confirmed_outcome":"YES","dispute_risk":"LOW","confidence":0.97,"source_url":"https://ex.com","expected_settlement_hours":4,"reason":"almost"}',
        model_name="gemini-3-flash-preview",
    )
    assert low_conf.is_approved("YES", min_confidence=0.98) is False

    # Dispute risk MEDIUM -> REJECTED
    med_risk = parse_bond_verdict_json(
        '{"fact_confirmed":true,"confirmed_outcome":"YES","dispute_risk":"MEDIUM","confidence":0.99,"source_url":"https://ex.com","expected_settlement_hours":4,"reason":"appeal possible"}',
        model_name="gemini-3-flash-preview",
    )
    assert med_risk.is_approved("YES", min_confidence=0.98) is False

    # Malformed JSON returns reason='malformed_llm_json' and is never accepted
    bad_json = parse_bond_verdict_json("{truncated_json", model_name="gemini-3-flash-preview")
    assert bad_json.reason == "malformed_llm_json"
    assert bad_json.is_approved("YES") is False

    # Integration test: HIGH risk cached permanently, NOT_CONFIRMED cached 4h, VertexBondError NOT cached!
    cfg = BondsConfig(db_path=str(tmp_path / "bonds.db"), recheck_delay_seconds=0.0)
    db = BondsDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)

    markets = [
        _make_gamma_market("0xhigh_risk", question="Ambiguous rule market", volume=300000.0),
        _make_gamma_market("0xnot_yet", question="Game still tomorrow", volume=250000.0),
        _make_gamma_market("0xmalformed", question="Broken JSON market", volume=200000.0),
    ]
    books = {
        "0xhigh_risk_yes": _book([(0.96, 500.0)], [(0.95, 500.0)]),
        "0xhigh_risk_no": _book([(0.05, 500.0)], [(0.03, 500.0)]),
        "0xnot_yet_yes": _book([(0.96, 500.0)], [(0.95, 500.0)]),
        "0xnot_yet_no": _book([(0.05, 500.0)], [(0.03, 500.0)]),
        "0xmalformed_yes": _book([(0.96, 500.0)], [(0.95, 500.0)]),
        "0xmalformed_no": _book([(0.05, 500.0)], [(0.03, 500.0)]),
    }
    calls: list[str] = []

    async def fake_verify(cand: Any, now_utc: datetime) -> BondVerificationResult:
        calls.append(cand.condition_id)
        if cand.condition_id == "0xhigh_risk":
            return BondVerificationResult(
                fact_confirmed=True,
                confirmed_outcome="YES",
                dispute_risk="HIGH",
                confidence=0.90,
                source_url="https://news.example/dispute",
                expected_settlement_hours=48.0,
                reason="Ambiguous wording likely to trigger UMA dispute.",
                model_name="gemini-3-flash-preview",
                used_grounding=True,
            )
        if cand.condition_id == "0xnot_yet":
            return BondVerificationResult(
                fact_confirmed=False,
                confirmed_outcome="NONE",
                dispute_risk="MEDIUM",
                confidence=0.0,
                source_url="",
                expected_settlement_hours=None,
                reason="Event has not concluded yet.",
                model_name="gemini-3-flash-preview",
                used_grounding=True,
            )
        raise VertexBondError("malformed_llm_json")

    verifier = VertexBondVerifier(VertexBondConfig(), transport_override=fake_verify)
    api = _FakeBondsAPI(markets, [books, books])
    engine = BondsEngine(cfg=cfg, db=db, api=api, verifier=verifier, now_fn=lambda: NOW)

    r1 = await engine.run_cycle()
    assert r1["verifications_live"] == 2  # high_risk + not_yet; malformed raised VertexBondError
    assert r1["vertex_errors"] == 1
    assert r1["opened_positions"] == 0

    # Verify DB cache state: HIGH risk has ttl_until=None (permanent), not_yet has +4h TTL, malformed NOT in table!
    c_high = await db.get_cached_verification("0xhigh_risk", "YES", now_iso="2099-01-01T00:00:00Z")
    assert c_high is not None and c_high["ttl_until"] is None
    c_not_yet = await db.get_cached_verification("0xnot_yet", "YES", now_iso=(NOW + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert c_not_yet is not None
    c_not_yet_expired = await db.get_cached_verification("0xnot_yet", "YES", now_iso=(NOW + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert c_not_yet_expired is None
    c_mal = await db.get_cached_verification("0xmalformed", "YES", now_iso=NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert c_mal is None

    # Cycle #2: 0xhigh_risk and 0xnot_yet hit cache (ZERO repeat LLM calls!), only 0xmalformed retries
    calls.clear()
    r2 = await engine.run_cycle()
    assert r2["verifications_cache_hits"] == 2
    assert calls == ["0xmalformed"]
    await db.close()


# ---------------------------------------------------------------------------
# 4. Anti-HFT RECHECK_3S (`SKIP_WINDOW_CLOSED`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recheck_3s_window_closed_logs_skip_and_opens_nothing(tmp_path: Path) -> None:
    cfg = BondsConfig(db_path=str(tmp_path / "recheck.db"), recheck_delay_seconds=3.0)
    db = BondsDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)

    m = _make_gamma_market("0xfomc", yes_price=0.97, fees_enabled=False)
    book_initial = {
        "0xfomc_yes": _book([(0.970, 500.0)], [(0.960, 500.0)]),
        "0xfomc_no": _book([(0.040, 500.0)], [(0.025, 500.0)]),
    }
    # After 3.0s pause, ask jumps to 0.995 -> window closed!
    book_after_3s = {
        "0xfomc_yes": _book([(0.995, 500.0)], [(0.990, 500.0)]),
        "0xfomc_no": _book([(0.010, 500.0)], [(0.005, 500.0)]),
    }
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    async def approve_all(cand: Any, now_utc: datetime) -> BondVerificationResult:
        return BondVerificationResult(
            fact_confirmed=True,
            confirmed_outcome="YES",
            dispute_risk="LOW",
            confidence=0.99,
            source_url="https://federalreserve.gov/fomc",
            expected_settlement_hours=4.0,
            reason="Officially confirmed.",
            model_name="gemini-3-flash-preview",
            used_grounding=True,
        )

    verifier = VertexBondVerifier(VertexBondConfig(), transport_override=approve_all)
    api = _FakeBondsAPI([m], [book_initial, book_after_3s])
    engine = BondsEngine(cfg=cfg, db=db, api=api, verifier=verifier, now_fn=lambda: NOW, sleep_fn=fake_sleep)

    res = await engine.run_cycle()
    assert sleeps == [3.0]
    assert res["window_closed_recheck"] == 1
    assert res["opened_positions"] == 0
    assert await db.get_open_positions() == []

    cur = await db.conn.execute("SELECT reason FROM skipped_signals")
    reasons = [r["reason"] for r in await cur.fetchall()]
    assert "SKIP_WINDOW_CLOSED" in reasons
    acct = await db.check_accounting()
    assert acct["accounting_ok"] is True and acct["cash_usd"] == 2000.0
    await db.close()


# ---------------------------------------------------------------------------
# 5. BOND_DISPUTE_STOP (< $0.85 & disputed), BOND_EARLY_EXIT (>= $0.997), Resolve & Accounting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispute_stop_early_exit_resolution_and_double_entry_accounting(tmp_path: Path) -> None:
    cfg = BondsConfig(db_path=str(tmp_path / "lifecycle.db"), recheck_delay_seconds=0.0)
    db = BondsDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)

    # 1) Open position #1 ($80 @ 0.96, 0% fee) -> then best_bid crashes to 0.80 (< $0.85) -> BOND_DISPUTE_STOP
    q1 = simulate_buy_bond(
        _book([(0.96, 500.0)], [(0.95, 500.0)]),
        target_budget_usd=80.0,
        fee_rate=0.0,
    )
    assert q1.ok is True
    await db.open_bond_position(
        condition_id="0xstop_bid",
        token_id="tok_stop_bid",
        event_slug="ev1",
        market_slug="m1",
        question="Dispute stop bid crash market",
        outcome="YES",
        quote=q1,
        fee_rate=0.0,
        fee_exponent=1.0,
        source_url="https://official.example/1",
        confidence=0.99,
        dispute_risk="LOW",
        end_date="2026-12-20T00:00:00Z",
    )

    # 2) Open position #2 ($80 @ 0.96, 0% fee) -> best_bid jumps to 0.998 (>= $0.997) -> BOND_EARLY_EXIT
    q2 = simulate_buy_bond(
        _book([(0.96, 500.0)], [(0.95, 500.0)]),
        target_budget_usd=80.0,
        fee_rate=0.0,
    )
    await db.open_bond_position(
        condition_id="0xearly",
        token_id="tok_early",
        event_slug="ev2",
        market_slug="m2",
        question="Early exit profit lock market",
        outcome="YES",
        quote=q2,
        fee_rate=0.0,
        fee_exponent=1.0,
        source_url="https://official.example/2",
        confidence=0.99,
        dispute_risk="LOW",
        end_date="2026-12-21T00:00:00Z",
    )

    # 3) Open position #3 ($80 @ 0.97, 0% fee) -> settles via CLOB winner ($1.00) -> RESOLVE
    q3 = simulate_buy_bond(
        _book([(0.97, 500.0)], [(0.96, 500.0)]),
        target_budget_usd=80.0,
        fee_rate=0.0,
    )
    await db.open_bond_position(
        condition_id="0xwin",
        token_id="tok_win",
        event_slug="ev3",
        market_slug="m3",
        question="Standard UMA resolved win market",
        outcome="YES",
        quote=q3,
        fee_rate=0.0,
        fee_exponent=1.0,
        source_url="https://official.example/3",
        confidence=0.99,
        dispute_risk="LOW",
        end_date="2026-12-19T10:00:00Z",
    )

    acct_open = await db.check_accounting()
    assert acct_open["accounting_ok"] is True
    assert abs(acct_open["open_cost_usd"] - 240.0) < 0.05

    exit_books = {
        "tok_stop_bid": _book([(0.82, 500.0)], [(0.80, 500.0)]),  # < $0.85 -> BOND_DISPUTE_STOP
        "tok_early": _book([(0.999, 500.0)], [(0.998, 500.0)]),  # >= $0.997 -> BOND_EARLY_EXIT
    }
    clob_markets = {
        "0xwin": {"tokens": [{"token_id": "tok_win", "outcome": "Yes", "winner": True}]},
    }
    api = _FakeBondsAPI([], [exit_books], clob_markets=clob_markets)
    verifier = VertexBondVerifier(VertexBondConfig(), transport_override=None)
    engine = BondsEngine(cfg=cfg, db=db, api=api, verifier=verifier, now_fn=lambda: NOW)

    resolved = await engine.process_resolutions()
    assert resolved == 1
    stops, earlies = await engine.process_active_position_exits()
    assert stops == 1
    assert earlies == 1
    assert await db.get_open_positions() == []

    # Verify actions in trades_log
    cur = await db.conn.execute("SELECT action FROM trades_log")
    actions = [r["action"] for r in await cur.fetchall()]
    assert "BOND_DISPUTE_STOP" in actions
    assert "BOND_EARLY_EXIT" in actions
    assert "RESOLVE" in actions

    # Double-entry invariant: cash + open_cost == 2000 + realized_pnl
    acct_final = await db.check_accounting()
    assert acct_final["accounting_ok"] is True
    assert abs(acct_final["drift_usd"]) < 0.01
    await db.close()


# ---------------------------------------------------------------------------
# 6. Risk Caps (4% single/event, 75% total, 25% reserve) & Kill-Switch (-8% / -12% / 10 API errors)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_risk_caps_and_kill_switch_daily_8pct_peak_12pct_and_api_errors(tmp_path: Path) -> None:
    cfg = BondsConfig(db_path=str(tmp_path / "ks.db"))
    # Risk caps at $2,000 equity: 4% ($80) single/event, 75% ($1,500) total, 25% ($500) cash reserve
    assert compute_position_budget_cap(cash_usd=2000.0, total_open_cost_usd=0.0, event_open_cost_usd=0.0, cfg=cfg) == 80.0
    assert compute_position_budget_cap(cash_usd=2000.0, total_open_cost_usd=0.0, event_open_cost_usd=80.0, cfg=cfg) == 0.0
    assert compute_position_budget_cap(cash_usd=540.0, total_open_cost_usd=1460.0, event_open_cost_usd=0.0, cfg=cfg) == 40.0

    db = BondsDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)
    await db.update_watermarks(peak_equity_usd=2000.0, daily_start_equity_usd=2000.0, daily_reset_date=NOW.strftime("%Y-%m-%d"))

    api = _FakeBondsAPI([], [{}])
    verifier = VertexBondVerifier(VertexBondConfig(), transport_override=None)
    engine = BondsEngine(cfg=cfg, db=db, api=api, verifier=verifier, now_fn=lambda: NOW)

    # -8.5% daily loss -> triggers Kill-Switch (-8%)
    await db.conn.execute("UPDATE bots_state SET cash_usd = 1830.0 WHERE bot_id = ?", (cfg.bot_id,))
    await db.conn.commit()
    ok1, reason1 = await engine.check_kill_switch_and_watermarks(NOW)
    assert ok1 is False and "daily_loss" in (reason1 or "")

    # -12.5% peak drawdown -> triggers Kill-Switch (-12%)
    await db.set_bot_active(True, None)
    await db.conn.execute(
        "UPDATE bots_state SET cash_usd = 1750.0, daily_start_equity_usd = 1780.0, peak_equity_usd = 2000.0 WHERE bot_id = ?",
        (cfg.bot_id,),
    )
    await db.conn.commit()
    ok2, reason2 = await engine.check_kill_switch_and_watermarks(NOW)
    assert ok2 is False and "max_drawdown" in (reason2 or "")

    # 10 consecutive API errors -> triggers Kill-Switch
    await db.set_bot_active(True, None)
    await db.conn.execute(
        "UPDATE bots_state SET cash_usd = 2000.0, daily_start_equity_usd = 2000.0, peak_equity_usd = 2000.0 WHERE bot_id = ?",
        (cfg.bot_id,),
    )
    await db.conn.commit()
    engine._consecutive_api_errors = 10
    ok3, reason3 = await engine.check_kill_switch_and_watermarks(NOW)
    assert ok3 is False and "api_errors" in (reason3 or "")
    await db.close()
