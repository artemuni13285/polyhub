"""Unit tests for sim_poly_arb: VWAP+fees math, NegRisk, Implication/Mutex payouts, RECHECK_3S, Vertex cache, accounting."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

ARB_ROOT = Path(__file__).resolve().parent.parent
if str(ARB_ROOT) not in sys.path:
    sys.path.insert(0, str(ARB_ROOT))

from src.config import ArbConfig, VertexVerifierConfig  # noqa: E402
from src.db import ArbDB, canonical_pair_key  # noqa: E402
from src.engine import ArbEngine, compute_bundle_budget_cap  # noqa: E402
from src.negrisk_detector import check_negrisk_complete_partition, discover_negrisk_candidates  # noqa: E402
from src.orderbook import (  # noqa: E402
    LegSpec,
    calc_apy_pct,
    calc_fee_per_share,
    evaluate_arb_bundle,
    extract_fee_schedule,
    passes_edge_threshold,
    simulate_buy_shares,
    simulate_sell_shares,
)
from src.pair_detector import build_pair_arb_spec, simulate_pair_world_payout  # noqa: E402
from src.pair_discovery import CandidatePair, extract_eligible_markets, generate_candidate_pairs  # noqa: E402
from src.vertex_verifier import PairVerificationResult, VertexPairVerifier, parse_verifier_json  # noqa: E402


NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)


def _book(asks: list[tuple[float, float]], bids: list[tuple[float, float]] | None = None) -> dict[str, Any]:
    return {
        "asks": [{"price": str(p), "size": str(s)} for p, s in asks],
        "bids": [{"price": str(p), "size": str(s)} for p, s in (bids or [])],
    }


def _make_leg(
    cid: str,
    tid: str,
    side: str = "YES",
    outcome: str = "YES",
    fee_rate: float = 0.01,
    fee_exp: float = 1.0,
    slug: str = "ev-1",
    days: float = 5.0,
) -> LegSpec:
    end = (NOW + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return LegSpec(
        condition_id=cid,
        event_slug=slug,
        event_title=f"Event {slug}",
        question=f"Question {cid}",
        outcome=outcome,
        side=side,
        token_id=tid,
        end_date=end,
        fee_rate=fee_rate,
        fee_exponent=fee_exp,
    )


def _make_negrisk_event(
    *,
    slug: str = "fed-cuts-2026",
    outcomes: list[tuple[str, float]] = (
        ("0 cuts", 0.30),
        ("1 cut", 0.40),
        ("2 or more cuts", 0.26),
    ),
    days: float = 5.0,
    neg_risk: bool = True,
    neg_risk_augmented: bool = False,
    neg_risk_other: bool = False,
    description: str = "Exactly one of the mutually exclusive outcomes will resolve to Yes.",
    fee_schedule: dict[str, Any] | None = None,
    fees_enabled: bool = True,
) -> dict[str, Any]:
    end_iso = (NOW + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mkts = []
    for idx, (label, yes_px) in enumerate(outcomes):
        m: dict[str, Any] = {
            "conditionId": f"0xnr_{slug}_{idx}",
            "question": f"Will {slug} be {label}?",
            "groupItemTitle": label,
            "description": description,
            "closed": False,
            "acceptingOrders": True,
            "enableOrderBook": True,
            "outcomes": json.dumps(["Yes", "No"]),
            "clobTokenIds": json.dumps([f"tok_{slug}_{idx}_yes", f"tok_{slug}_{idx}_no"]),
            "outcomePrices": json.dumps([str(yes_px), str(round(1.0 - yes_px, 4))]),
            "endDate": end_iso,
            "liquidityNum": 25000.0,
            "feesEnabled": fees_enabled,
        }
        if fee_schedule is not None:
            m["feeSchedule"] = fee_schedule
        mkts.append(m)
    return {
        "id": f"ev_{slug}",
        "slug": slug,
        "title": f"Event {slug}",
        "description": description,
        "negRisk": neg_risk,
        "enableNegRisk": neg_risk,
        "negRiskAugmented": neg_risk_augmented,
        "negRiskOther": neg_risk_other,
        "closed": False,
        "active": True,
        "endDate": end_iso,
        "markets": mkts,
    }


class _FakeArbAPI:
    """Deterministic in-memory Polymarket API stub supporting sequential book snapshots for RECHECK_3S."""

    def __init__(
        self,
        events: list[dict[str, Any]],
        book_snapshots: list[dict[str, dict[str, Any] | None]],
        clob_markets: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._events = events
        self._book_snapshots = list(book_snapshots)
        self._book_call_idx = 0
        self._clob_markets = clob_markets or {}
        self.http_429_count = 0

    async def fetch_active_events(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return self._events

    async def get_orderbooks_batch(self, token_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        idx = min(self._book_call_idx, len(self._book_snapshots) - 1)
        self._book_call_idx += 1
        snap = self._book_snapshots[idx]
        return {tid: snap.get(tid) for tid in token_ids}

    async def get_clob_market(self, condition_id: str) -> dict[str, Any] | None:
        return self._clob_markets.get(condition_id)

    async def get_gamma_market_for_resolution(self, condition_id: str) -> dict[str, Any] | None:
        return None


# ---------------------------------------------------------------------------
# 1. Multi-level VWAP, Gamma feeSchedule, Horizon & Depth Math
# ---------------------------------------------------------------------------


def test_gamma_fee_schedule_extraction_and_multilevel_vwap() -> None:
    assert extract_fee_schedule({"feesEnabled": False}) == (0.0, 1.0)
    assert extract_fee_schedule({"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}}) == (0.05, 1.0)
    assert extract_fee_schedule({"feeSchedule": '{"rate": 0.02, "exponent": 2}'}) == (0.02, 2.0)

    # Multi-level asks: 40 shares @ 0.40, 60 shares @ 0.42 -> buy 70 shares
    book = _book([(0.42, 60.0), (0.40, 40.0)])  # intentionally unsorted to verify explicit sort
    walk = simulate_buy_shares(book, shares=70.0, fee_rate=0.05, fee_exponent=1.0, max_ask_slippage_abs=0.03)
    assert walk.ok is True
    assert walk.levels_used == 2
    expected_trade = 40.0 * 0.40 + 30.0 * 0.42  # 16.0 + 12.6 = 28.6
    expected_fee = 40.0 * calc_fee_per_share(0.40, 0.05, 1.0) + 30.0 * calc_fee_per_share(0.42, 0.05, 1.0)
    assert abs(walk.trade_usd - expected_trade) < 1e-6
    assert abs(walk.fee_usd - expected_fee) < 1e-6
    assert abs(walk.cost_usd - (expected_trade + expected_fee)) < 1e-6
    assert abs((walk.vwap or 0.0) - expected_trade / 70.0) < 1e-6
    assert abs((walk.effective_price or 0.0) - (expected_trade + expected_fee) / 70.0) < 1e-6


def test_negrisk_basket_multilevel_vwap_fees_and_depth_buffer() -> None:
    legs = [
        _make_leg("c1", "t1", fee_rate=0.01),
        _make_leg("c2", "t2", fee_rate=0.01),
        _make_leg("c3", "t3", fee_rate=0.01),
    ]
    # Sum of best asks = 0.30 + 0.35 + 0.30 = 0.95; fees ~ 0.0021+0.002275+0.0021 = 0.006475 -> cost_per_set ~ 0.9565
    # Leg 3 has 90 shares eligible -> max_shares_by_depth = 90 / 1.5 = 60.0 shares -> cost ~ $57.4 <= $100
    books = {
        "t1": _book([(0.30, 120.0), (0.31, 100.0)]),
        "t2": _book([(0.35, 50.0), (0.36, 150.0)]),
        "t3": _book([(0.30, 90.0)]),
    }
    q = evaluate_arb_bundle(
        legs,
        books,
        days_to_expiry=5.0,
        budget_cap_usd=100.0,
        min_bundle_usd=10.0,
        depth_buffer_multiplier=1.5,
    )
    assert q.ok is True
    assert abs(q.shares - 60.0) < 1e-4
    assert q.cost_per_set <= 0.985
    assert q.net_edge >= 0.015
    assert q.min_depth_ratio >= 1.5
    # Verify multi-level VWAP on leg 2 (50 @ 0.35 + 10 @ 0.36 = 21.1 / 60 = 0.351667)
    leg2_walk = q.legs[1][1]
    assert abs((leg2_walk.vwap or 0.0) - (50.0 * 0.35 + 10.0 * 0.36) / 60.0) < 1e-5
    assert abs(sum(w.cost_usd for _, w in q.legs) - q.total_cost_usd) < 1e-3

    # Horizon 8..30d gate: 1.8% edge at 25 days gives APY = 26.8% < 40% AND < 2.5% -> SKIP_EDGE
    ok_25d, edge_25d, apy_25d = passes_edge_threshold(0.982, days_to_expiry=25.0)
    assert ok_25d is False
    assert edge_25d < 0.025 and apy_25d < 40.0

    # Same 1.8% edge at 10 days gives APY = 66.9% >= 40% -> PASSES
    ok_10d, _, apy_10d = passes_edge_threshold(0.982, days_to_expiry=10.0)
    assert ok_10d is True and apy_10d >= 40.0

    # 2.6% edge at 28 days passes via >= 2.5% floor
    ok_28d, _, _ = passes_edge_threshold(0.974, days_to_expiry=28.0)
    assert ok_28d is True

    # Thin book where eligible shares / 1.5 gives < $10 -> SKIP_LIQUIDITY
    thin_books = {
        "t1": _book([(0.30, 120.0)]),
        "t2": _book([(0.35, 120.0)]),
        "t3": _book([(0.30, 12.0)]),  # 12 / 1.5 = 8 shares -> $7.6 < $10
    }
    q_thin = evaluate_arb_bundle(legs, thin_books, days_to_expiry=5.0, budget_cap_usd=100.0)
    assert q_thin.ok is False
    assert q_thin.skip_reason == "SKIP_LIQUIDITY"


def test_negrisk_complete_partition_checks() -> None:
    # Valid complete partition with lower & upper numeric tails
    ev_ok = _make_negrisk_event()
    cand, reason = check_negrisk_complete_partition(ev_ok, now_utc=NOW)
    assert cand is not None and reason == "ok"
    assert len(cand.legs) == 3

    # Missing upper tail in numeric range without "Other" -> rejected
    ev_incomplete = _make_negrisk_event(
        outcomes=[("0 cuts", 0.30), ("1 cut", 0.35), ("2 cuts", 0.25)],
    )
    cand2, reason2 = check_negrisk_complete_partition(ev_incomplete, now_utc=NOW)
    assert cand2 is None and reason2 == "incomplete_numeric_range_tails"

    # negRiskAugmented=True without an "Other" leg -> rejected
    ev_aug = _make_negrisk_event(neg_risk_augmented=True)
    cand3, reason3 = check_negrisk_complete_partition(ev_aug, now_utc=NOW)
    assert cand3 is None and reason3 == "augmented_negrisk_without_other"

    # Placeholder slot ("Candidate A") -> rejected
    ev_placeholder = _make_negrisk_event(
        outcomes=[("Candidate A", 0.40), ("Alice Smith", 0.35), ("Other", 0.20)],
    )
    assert check_negrisk_complete_partition(ev_placeholder, now_utc=NOW)[1] == "placeholder_leg_present"

    # negRiskOther=True without "Other" leg -> rejected; WITH "Other" leg -> accepted
    ev_no_other = _make_negrisk_event(
        outcomes=[("Alice Smith", 0.40), ("Bob Jones", 0.35), ("Carol White", 0.20)],
        neg_risk_other=True,
    )
    assert check_negrisk_complete_partition(ev_no_other, now_utc=NOW)[1] == "missing_other_bucket"

    ev_with_other = _make_negrisk_event(
        outcomes=[("Alice Smith", 0.40), ("Bob Jones", 0.35), ("Other", 0.20)],
        neg_risk_other=True,
    )
    assert check_negrisk_complete_partition(ev_with_other, now_utc=NOW)[0] is not None


# ---------------------------------------------------------------------------
# 2. Implication (A => B) & MUTEX Payout Guarantees across ALL Valid Worlds
# ---------------------------------------------------------------------------


def test_implication_and_mutex_payout_floor_across_all_valid_worlds() -> None:
    shares = 100.0
    # IMPLICATION_A_TO_B (A => B): buy NO_A + YES_B. Valid worlds: (1,1), (0,1), (0,0)
    p_11 = simulate_pair_world_payout("IMPLICATION_A_TO_B", a_yes=True, b_yes=True, shares=shares)
    p_01 = simulate_pair_world_payout("IMPLICATION_A_TO_B", a_yes=False, b_yes=True, shares=shares)
    p_00 = simulate_pair_world_payout("IMPLICATION_A_TO_B", a_yes=False, b_yes=False, shares=shares)
    assert p_11 == 100.0  # $1.00 * Q
    assert p_01 == 200.0  # $2.00 * Q (double win!)
    assert p_00 == 100.0  # $1.00 * Q
    assert min(p_11, p_01, p_00) >= 1.0 * shares

    # IMPLICATION_B_TO_A (B => A): buy NO_B + YES_A. Valid worlds: (1,1), (1,0), (0,0)
    assert simulate_pair_world_payout("IMPLICATION_B_TO_A", a_yes=True, b_yes=True, shares=shares) == 100.0
    assert simulate_pair_world_payout("IMPLICATION_B_TO_A", a_yes=True, b_yes=False, shares=shares) == 200.0
    assert simulate_pair_world_payout("IMPLICATION_B_TO_A", a_yes=False, b_yes=False, shares=shares) == 100.0

    # MUTEX (NOT(A and B)): buy NO_A + NO_B. Valid worlds: (1,0), (0,1), (0,0)
    m_10 = simulate_pair_world_payout("MUTEX", a_yes=True, b_yes=False, shares=shares)
    m_01 = simulate_pair_world_payout("MUTEX", a_yes=False, b_yes=True, shares=shares)
    m_00 = simulate_pair_world_payout("MUTEX", a_yes=False, b_yes=False, shares=shares)
    assert m_10 == 100.0
    assert m_01 == 100.0
    assert m_00 == 200.0  # $2.00 * Q (double win!)
    assert min(m_10, m_01, m_00) >= 1.0 * shares

    # Also verify exact leg tokens chosen by build_pair_arb_spec
    end_iso = (NOW + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = {
        "id": 7,
        "condition_id_a": "0xaaa",
        "condition_id_b": "0xbbb",
        "question_a": "Will BTC hit $120k by Dec 23?",
        "question_b": "Will BTC hit $110k by Dec 23?",
        "event_slug_a": "btc-120k",
        "event_slug_b": "btc-110k",
        "yes_token_a": "ya",
        "no_token_a": "na",
        "yes_token_b": "yb",
        "no_token_b": "nb",
        "end_date_a": end_iso,
        "end_date_b": end_iso,
        "fee_rate_a": 0.01,
        "fee_exp_a": 1.0,
        "fee_rate_b": 0.01,
        "fee_exp_b": 1.0,
        "relation_type": "IMPLICATION_A_TO_B",
    }
    spec, reason = build_pair_arb_spec(row, now_utc=NOW)
    assert spec is not None and reason == "ok"
    assert spec.strategy_kind == "IMPLICATION_PAIR"
    assert [(leg.side, leg.token_id) for leg in spec.legs] == [("NO", "na"), ("YES", "yb")]

    row_mutex = dict(row, relation_type="MUTEX")
    spec_m, _ = build_pair_arb_spec(row_mutex, now_utc=NOW)
    assert spec_m is not None and spec_m.strategy_kind == "MUTEX_PAIR"
    assert [(leg.side, leg.token_id) for leg in spec_m.legs] == [("NO", "na"), ("NO", "nb")]


# ---------------------------------------------------------------------------
# 3. RECHECK_3S Anti-HFT Filter (Window Closed vs Window Survived)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recheck_3s_window_closed_logs_skip_and_opens_nothing(tmp_path: Path) -> None:
    cfg = ArbConfig(db_path=str(tmp_path / "sim_arb.db"), recheck_delay_seconds=3.0)
    db = ArbDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)

    ev = _make_negrisk_event(fee_schedule={"rate": 0.0, "exponent": 1}, fees_enabled=False)
    # Initial books: 0.30 + 0.35 + 0.30 = 0.95 (5% edge!)
    snap1 = {
        "tok_fed-cuts-2026_0_yes": _book([(0.30, 300.0)]),
        "tok_fed-cuts-2026_1_yes": _book([(0.35, 300.0)]),
        "tok_fed-cuts-2026_2_yes": _book([(0.30, 300.0)]),
    }
    # After 3.0s pause: arb window disappeared (0.34 + 0.36 + 0.30 = 1.00)
    snap2 = {
        "tok_fed-cuts-2026_0_yes": _book([(0.34, 300.0)]),
        "tok_fed-cuts-2026_1_yes": _book([(0.36, 300.0)]),
        "tok_fed-cuts-2026_2_yes": _book([(0.30, 300.0)]),
    }
    api = _FakeArbAPI([ev], [snap1, snap2])
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    verifier = VertexPairVerifier(VertexVerifierConfig(), transport_override=None)
    engine = ArbEngine(cfg=cfg, db=db, api=api, verifier=verifier, sleep_fn=fake_sleep, now_fn=lambda: NOW)

    summary = await engine.run_once(force_pair_discovery=False)
    assert sleeps == [3.0]
    assert summary["opened_bundles"] == 0
    assert summary["window_closed_recheck"] == 1
    assert await db.get_open_positions() == []
    assert await db.get_open_groups() == []

    # Verify SKIP_WINDOW_CLOSED recorded in skipped_signals and cash untouched
    async with db.conn.execute("SELECT reason, arb_group_key FROM skipped_signals") as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    assert any(r["reason"] == "SKIP_WINDOW_CLOSED" and r["arb_group_key"] == "NEGRISK:fed-cuts-2026" for r in rows)

    acct = await db.check_accounting()
    assert acct["accounting_ok"] is True
    assert acct["cash_usd"] == 2000.0
    await db.close()


@pytest.mark.asyncio
async def test_recheck_3s_survives_opens_atomically_and_dedups(tmp_path: Path) -> None:
    cfg = ArbConfig(db_path=str(tmp_path / "sim_arb.db"), recheck_delay_seconds=3.0)
    db = ArbDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)

    ev = _make_negrisk_event(fee_schedule={"rate": 0.01, "exponent": 1}, fees_enabled=True)
    live_books = {
        "tok_fed-cuts-2026_0_yes": _book([(0.30, 300.0)]),
        "tok_fed-cuts-2026_1_yes": _book([(0.35, 300.0)]),
        "tok_fed-cuts-2026_2_yes": _book([(0.30, 300.0)]),
    }
    api = _FakeArbAPI([ev], [live_books, live_books, live_books])
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    verifier = VertexPairVerifier(VertexVerifierConfig(), transport_override=None)
    engine = ArbEngine(cfg=cfg, db=db, api=api, verifier=verifier, sleep_fn=fake_sleep, now_fn=lambda: NOW)

    s1 = await engine.run_once(force_pair_discovery=False)
    assert s1["opened_bundles"] == 1
    assert sleeps == [3.0]

    open_pos = await db.get_open_positions()
    assert len(open_pos) == 3
    group_ids = {p["arb_group_id"] for p in open_pos}
    assert len(group_ids) == 1
    # All legs have identical share count Q and total cost <= $100 (5% of $2,000)
    shares_set = {round(float(p["shares"]), 4) for p in open_pos}
    assert len(shares_set) == 1
    total_cost = sum(float(p["cost_usd"]) for p in open_pos)
    assert 90.0 <= total_cost <= 100.01

    # Second cycle MUST NOT reopen duplicate open group
    s2 = await engine.run_once(force_pair_discovery=False)
    assert s2["opened_bundles"] == 0
    assert len(await db.get_open_positions()) == 3

    acct = await db.check_accounting()
    assert acct["accounting_ok"] is True
    assert abs((acct["cash_usd"] + acct["open_cost_usd"]) - 2000.0) < 0.01
    await db.close()


# ---------------------------------------------------------------------------
# 4. Vertex AI Caching in `arb_pairs` (Zero Duplicate LLM Calls)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vertex_pair_caching_prevents_repeat_llm_calls(tmp_path: Path) -> None:
    cfg = ArbConfig(db_path=str(tmp_path / "sim_arb.db"), recheck_delay_seconds=0.0)
    db = ArbDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)

    end_iso = (NOW + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Non-NegRisk BTC price ladder event with 3 liquid markets -> generates candidate pairs
    btc_event = {
        "id": "ev_btc_ladder",
        "slug": "what-price-will-bitcoin-hit-dec",
        "title": "What price will Bitcoin hit in December?",
        "description": "Resolves via Binance BTC/USDT 1m candle high before Dec 24 23:59 UTC.",
        "negRisk": False,
        "closed": False,
        "active": True,
        "endDate": end_iso,
        "tags": [{"slug": "bitcoin"}, {"slug": "crypto"}],
        "markets": [
            {
                "conditionId": "0xbtc_120k",
                "question": "Will Bitcoin reach $120,000 by Dec 24?",
                "description": "Binance BTC/USDT high >= 120000 before Dec 24 23:59 UTC.",
                "closed": False,
                "acceptingOrders": True,
                "enableOrderBook": True,
                "outcomes": json.dumps(["Yes", "No"]),
                "clobTokenIds": json.dumps(["y120", "n120"]),
                "outcomePrices": json.dumps(["0.30", "0.70"]),
                "endDate": end_iso,
                "liquidityNum": 50000.0,
                "feesEnabled": True,
                "feeSchedule": {"rate": 0.01, "exponent": 1},
            },
            {
                "conditionId": "0xbtc_110k",
                "question": "Will Bitcoin reach $110,000 by Dec 24?",
                "description": "Binance BTC/USDT high >= 110000 before Dec 24 23:59 UTC.",
                "closed": False,
                "acceptingOrders": True,
                "enableOrderBook": True,
                "outcomes": json.dumps(["Yes", "No"]),
                "clobTokenIds": json.dumps(["y110", "n110"]),
                "outcomePrices": json.dumps(["0.60", "0.40"]),
                "endDate": end_iso,
                "liquidityNum": 60000.0,
                "feesEnabled": True,
                "feeSchedule": {"rate": 0.01, "exponent": 1},
            },
            {
                "conditionId": "0xbtc_unrelated",
                "question": "Will Bitcoin ETF volume beat record by Dec 24?",
                "description": "Bloomberg ETF volume.",
                "closed": False,
                "acceptingOrders": True,
                "enableOrderBook": True,
                "outcomes": json.dumps(["Yes", "No"]),
                "clobTokenIds": json.dumps(["yetf", "netf"]),
                "outcomePrices": json.dumps(["0.50", "0.50"]),
                "endDate": end_iso,
                "liquidityNum": 20000.0,
                "feesEnabled": False,
            },
        ],
    }

    llm_calls: list[str] = []

    async def fake_verify(pair: CandidatePair) -> PairVerificationResult:
        llm_calls.append(pair.pair_key)
        qa = pair.market_a.question.lower()
        qb = pair.market_b.question.lower()
        if "120,000" in qb and "110,000" in qa:
            return PairVerificationResult(
                relation_type="IMPLICATION_B_TO_A",
                strict_entailment=True,
                same_oracle=True,
                confidence=0.99,
                reason="Reaching $120k strictly implies reaching $110k on identical Binance BTC/USDT feed.",
                model_name="gemini-3-flash-preview",
                tokens_in=400,
                tokens_out=60,
            )
        if "120,000" in qa and "110,000" in qb:
            return PairVerificationResult(
                relation_type="IMPLICATION_A_TO_B",
                strict_entailment=True,
                same_oracle=True,
                confidence=0.99,
                reason="Reaching $120k strictly implies reaching $110k on identical Binance BTC/USDT feed.",
                model_name="gemini-3-flash-preview",
                tokens_in=400,
                tokens_out=60,
            )
        return PairVerificationResult(
            relation_type="NONE",
            strict_entailment=False,
            same_oracle=False,
            confidence=0.20,
            reason="Different oracles (Bloomberg ETF volume vs Binance spot price).",
            model_name="gemini-3-flash-preview",
            tokens_in=380,
            tokens_out=55,
        )

    verifier = VertexPairVerifier(VertexVerifierConfig(), transport_override=fake_verify)
    api = _FakeArbAPI([btc_event], [{}])
    engine = ArbEngine(cfg=cfg, db=db, api=api, verifier=verifier, now_fn=lambda: NOW)

    # First discovery run calls Vertex AI for new candidate pairs and caches BOTH accepted and rejected
    d1 = await engine.run_pair_discovery([btc_event], now_utc=NOW, force=True)
    assert d1["verified"] >= 1
    assert d1["accepted"] == 1
    calls_after_first = len(llm_calls)
    assert calls_after_first == d1["verified"]

    # Second discovery run (forced!) MUST make ZERO repeat LLM calls because all pairs are cached in arb_pairs
    d2 = await engine.run_pair_discovery([btc_event], now_utc=NOW, force=True)
    assert d2["candidates_new"] == 0
    assert d2["verified"] == 0
    assert len(llm_calls) == calls_after_first

    # Confirm canonical key symmetry
    assert canonical_pair_key("0xbtc_120k", "0xbtc_110k") == canonical_pair_key("0xbtc_110k", "0xbtc_120k")

    # Confirm parser handles markdown fenced JSON safely
    parsed = parse_verifier_json(
        '```json\n{"relation_type":"MUTEX","strict_entailment":true,"same_oracle":true,"confidence":0.97,"reason":"ok"}\n```',
        model_name="gemini-3-flash-preview",
    )
    assert parsed.is_accepted is True and parsed.relation_type == "MUTEX"
    await db.close()


# ---------------------------------------------------------------------------
# 5. Double-Entry Accounting, Resolution, ARB_EARLY_EXIT & Risk Limits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accounting_resolution_and_early_exit_lifecycle(tmp_path: Path) -> None:
    cfg = ArbConfig(db_path=str(tmp_path / "sim_arb.db"), recheck_delay_seconds=0.0)
    db = ArbDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)

    # 1) Open an IMPLICATION_PAIR (A => B: NO_A @ 0.45 + YES_B @ 0.50 = 0.95, 0% fee)
    legs = [
        _make_leg("cid_a", "tok_no_a", side="NO", outcome="NO", fee_rate=0.0, slug="imp-ev"),
        _make_leg("cid_b", "tok_yes_b", side="YES", outcome="YES", fee_rate=0.0, slug="imp-ev"),
    ]
    books_open = {
        "tok_no_a": _book([(0.45, 500.0)]),
        "tok_yes_b": _book([(0.50, 500.0)]),
    }
    q = evaluate_arb_bundle(legs, books_open, days_to_expiry=4.0, budget_cap_usd=95.0)
    assert q.ok is True and abs(q.shares - 100.0) < 0.01

    gid1, pos_ids1, cash1 = await db.open_arb_bundle_atomic(
        strategy_kind="IMPLICATION_PAIR",
        arb_group_key="IMP:cid_a:cid_b",
        title="A => B",
        event_slug="imp-ev",
        quote=q,
        max_payout_per_set=2.0,
    )
    assert len(pos_ids1) == 2
    assert abs(cash1 - (2000.0 - 95.0)) < 0.02
    acct1 = await db.check_accounting()
    assert acct1["accounting_ok"] is True

    # Resolve world (A=NO, B=YES) -> DOUBLE WIN: both legs pay $1.00 * Q = $200.00 total (+$105 profit!)
    open_legs = await db.get_positions_for_group(gid1)
    for pos in open_legs:
        await db.resolve_position(position=pos, settlement_price=1.0, note="resolved_binary (WIN)")

    acct2 = await db.check_accounting()
    assert acct2["accounting_ok"] is True
    assert abs(acct2["realized_pnl_usd"] - 105.0) < 0.05
    assert abs(acct2["cash_usd"] - 2105.0) < 0.05
    assert acct2["open_cost_usd"] == 0.0

    # 2) Open second bundle and close via ARB_EARLY_EXIT when bids sum to $1.02 >= $1.01
    legs2 = [
        _make_leg("cid_c", "tok_no_c", side="NO", outcome="NO", fee_rate=0.0, slug="imp-ev2"),
        _make_leg("cid_d", "tok_yes_d", side="YES", outcome="YES", fee_rate=0.0, slug="imp-ev2"),
    ]
    books_open2 = {
        "tok_no_c": _book([(0.46, 500.0)]),
        "tok_yes_d": _book([(0.50, 500.0)]),
    }
    q2 = evaluate_arb_bundle(legs2, books_open2, days_to_expiry=4.0, budget_cap_usd=96.0)
    assert q2.ok is True
    gid2, _, _ = await db.open_arb_bundle_atomic(
        strategy_kind="IMPLICATION_PAIR",
        arb_group_key="IMP:cid_c:cid_d",
        title="C => D",
        event_slug="imp-ev2",
        quote=q2,
        max_payout_per_set=2.0,
    )

    books_exit = {
        "tok_no_c": _book([(0.55, 500.0)], bids=[(0.52, 500.0)]),
        "tok_yes_d": _book([(0.52, 500.0)], bids=[(0.50, 500.0)]),  # bid sum = 1.02 >= 1.01
    }
    api = _FakeArbAPI([], [books_exit])
    verifier = VertexPairVerifier(VertexVerifierConfig(), transport_override=None)
    engine = ArbEngine(cfg=cfg, db=db, api=api, verifier=verifier, now_fn=lambda: NOW)
    exited = await engine.process_early_exits()
    assert exited == 1
    assert await db.get_open_positions() == []

    acct3 = await db.check_accounting()
    assert acct3["accounting_ok"] is True
    assert abs(acct3["cash_usd"] - (2105.0 + (102.0 - 96.0))) < 0.05

    # Risk cap calculation check: $2000 equity -> 5% bundle ($100), 10% event ($200), 70% total ($1400), 30% cash reserve ($600)
    assert compute_bundle_budget_cap(cash_usd=2000.0, total_open_cost_usd=0.0, event_open_cost_usd=0.0, cfg=cfg) == 100.0
    assert compute_bundle_budget_cap(cash_usd=640.0, total_open_cost_usd=1360.0, event_open_cost_usd=0.0, cfg=cfg) == 40.0
    assert compute_bundle_budget_cap(cash_usd=1850.0, total_open_cost_usd=150.0, event_open_cost_usd=150.0, cfg=cfg) == 50.0
    await db.close()


@pytest.mark.asyncio
async def test_kill_switch_daily_drawdown_total_drawdown_and_api_errors(tmp_path: Path) -> None:
    cfg = ArbConfig(db_path=str(tmp_path / "ks.db"))
    db = ArbDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=2000.0)
    await db.set_meta("daily_reset_date", NOW.strftime("%Y-%m-%d"))

    api = _FakeArbAPI([], [{}])
    verifier = VertexPairVerifier(VertexVerifierConfig(), transport_override=None)
    engine = ArbEngine(cfg=cfg, db=db, api=api, verifier=verifier, now_fn=lambda: NOW)

    # Simulate -10.5% daily drawdown -> triggers kill-switch
    await db.conn.execute("UPDATE bots_state SET cash_usd = 1790.0 WHERE bot_id = ?", (cfg.bot_id,))
    await db.conn.commit()
    ok, reason = await engine.check_kill_switch_and_watermarks(NOW)
    assert ok is False and reason is not None and "daily_loss" in reason

    # Reactivate & reset daily watermark, test -15.5% total drawdown from peak
    await db.set_bot_active(True, None)
    await db.conn.execute(
        "UPDATE bots_state SET cash_usd = 1690.0, daily_start_equity_usd = 1700.0, peak_equity_usd = 2000.0 WHERE bot_id = ?",
        (cfg.bot_id,),
    )
    await db.conn.commit()
    ok2, reason2 = await engine.check_kill_switch_and_watermarks(NOW)
    assert ok2 is False and reason2 is not None and "max_drawdown" in reason2

    # Reactivate & test 10 consecutive API errors
    await db.set_bot_active(True, None)
    await db.conn.execute(
        "UPDATE bots_state SET cash_usd = 2000.0, daily_start_equity_usd = 2000.0, peak_equity_usd = 2000.0 WHERE bot_id = ?",
        (cfg.bot_id,),
    )
    await db.conn.commit()
    engine._consecutive_api_errors = 10
    ok3, reason3 = await engine.check_kill_switch_and_watermarks(NOW)
    assert ok3 is False and reason3 is not None and "api_errors" in reason3
    await db.close()


def test_pair_discovery_filters_range_buckets_and_prioritizes_monotonic_ladders() -> None:
    from src.pair_discovery import extract_eligible_markets, generate_candidate_pairs

    end_short = (NOW + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_long = (NOW + timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ")

    events = [
        # Two NegRisk tweet-range bucket events (noise that must be skipped)
        {
            "slug": "elon-tweets-dec-15-22",
            "title": "Elon Musk # tweets December 15 - December 22, 2026?",
            "negRisk": True,
            "active": True,
            "closed": False,
            "endDate": end_short,
            "markets": [
                {
                    "conditionId": "0xelon1_a",
                    "question": "Will Elon Musk post 320-339 tweets from December 15 to December 22?",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.08", "0.92"]',
                    "clobTokenIds": '["e1a_y", "e1a_n"]',
                    "liquidityNum": 80000,
                    "endDate": end_short,
                    "acceptingOrders": True,
                    "enableOrderBook": True,
                },
            ],
        },
        {
            "slug": "elon-tweets-dec-18-25",
            "title": "Elon Musk # tweets December 18 - December 25, 2026?",
            "negRisk": True,
            "active": True,
            "closed": False,
            "endDate": end_long,
            "markets": [
                {
                    "conditionId": "0xelon2_a",
                    "question": "Will Elon Musk post 340-359 tweets from December 18 to December 25?",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.08", "0.92"]',
                    "clobTokenIds": '["e2a_y", "e2a_n"]',
                    "liquidityNum": 80000,
                    "endDate": end_long,
                    "acceptingOrders": True,
                    "enableOrderBook": True,
                },
            ],
        },
        # Genuine non-NegRisk monotonic BTC ladder + cross-event deadline ladder
        {
            "slug": "btc-dec-14-20",
            "title": "What price will Bitcoin hit December 14-20?",
            "negRisk": False,
            "active": True,
            "closed": False,
            "endDate": end_short,
            "markets": [
                {
                    "conditionId": "0xbtc_short_60k",
                    "question": "Will Bitcoin reach $60,000 December 14-20?",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.42", "0.58"]',
                    "clobTokenIds": '["b1_y", "b1_n"]',
                    "liquidityNum": 30000,
                    "endDate": end_short,
                    "acceptingOrders": True,
                    "enableOrderBook": True,
                },
            ],
        },
        {
            "slug": "btc-december-2026",
            "title": "What price will Bitcoin hit in December 2026?",
            "negRisk": False,
            "active": True,
            "closed": False,
            "endDate": end_long,
            "markets": [
                {
                    "conditionId": "0xbtc_dec_60k",
                    "question": "Will Bitcoin reach $60,000 in December?",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.55", "0.45"]',
                    "clobTokenIds": '["b2_y", "b2_n"]',
                    "liquidityNum": 40000,
                    "endDate": end_long,
                    "acceptingOrders": True,
                    "enableOrderBook": True,
                },
                {
                    "conditionId": "0xbtc_dec_70k",
                    "question": "Will Bitcoin reach $70,000 in December?",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.25", "0.75"]',
                    "clobTokenIds": '["b3_y", "b3_n"]',
                    "liquidityNum": 35000,
                    "endDate": end_long,
                    "acceptingOrders": True,
                    "enableOrderBook": True,
                },
            ],
        },
    ]

    eligible = extract_eligible_markets(events, now_utc=NOW, min_liquidity_usd=5000.0, max_days_to_expiry=30.0)
    cands = generate_candidate_pairs(eligible, cached_pair_keys=set(), max_pairs=10)
    pair_keys = {c.pair_key for c in cands}

    # Tweet range-bucket cross pair MUST be excluded
    assert canonical_pair_key("0xelon1_a", "0xelon2_a") not in pair_keys
    # Both same-event threshold ladder ($60k vs $70k) and cross-event deadline ladder ($60k Dec 14-20 vs Dec) MUST appear
    assert canonical_pair_key("0xbtc_dec_60k", "0xbtc_dec_70k") in pair_keys
    assert canonical_pair_key("0xbtc_short_60k", "0xbtc_dec_60k") in pair_keys


def test_vertex_fallback_config_uses_gemini_3_1_pro_and_no_deprecated_2_5(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audit 2026-12-24 fix: poly_arb Vertex fallback must point to gemini-3.1-pro-preview (zero gemini-2.5-* 404)."""
    monkeypatch.delenv("VERTEX_FALLBACK_MODELS", raising=False)
    default_vx = VertexVerifierConfig()
    assert "gemini-3.1-pro-preview" in default_vx.fallback_models
    assert all("gemini-2.5" not in m for m in default_vx.fallback_models)

    cfg = ArbConfig.from_file(ARB_ROOT / "config.json")
    assert cfg.vertex.location == "global"
    assert cfg.vertex.model == "gemini-3-flash-preview"
    assert cfg.vertex.fallback_models == ("gemini-3.1-pro-preview",)
    assert all("gemini-2.5" not in m for m in cfg.vertex.fallback_models)

    env_example = (ARB_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "VERTEX_FALLBACK_MODELS=gemini-3.1-pro-preview" in env_example
    assert "gemini-2.5" not in env_example

