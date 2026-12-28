"""Unit & integration tests for sim_poly_trackers (Stage 3)."""

from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from src.buckets import (
    extract_slug_from_market_link,
    parse_and_validate_event_buckets,
    parse_bucket_bounds,
    validate_window_alignment,
)
from src.config import TrackersConfig
from src.db import TrackersDB
from src.engine import TrackersEngine
from src.model import (
    CountBucketBounds,
    HourlyIntensityProfile,
    calibrate_hourly_profile,
    compute_negbin_bucket_probabilities,
    evaluate_brier_calibration,
    forecast_window,
)
from src.orderbook import (
    compute_kelly_stake_usd,
    compute_taker_fee_usd,
    extract_fee_schedule,
    simulate_buy_tracker,
    simulate_sell_shares,
)


# ---------------------------------------------------------------------------
# 1. Bucket Range Parsing & Partition Completeness Validation
# ---------------------------------------------------------------------------


def test_parse_bucket_bounds_all_formats() -> None:
    b1 = parse_bucket_bounds("<20")
    assert b1 is not None and (b1.lower, b1.upper) == (0, 19)

    b2 = parse_bucket_bounds("< 100")
    assert b2 is not None and (b2.lower, b2.upper) == (0, 99)

    b3 = parse_bucket_bounds("100–119")
    assert b3 is not None and (b3.lower, b3.upper) == (100, 119)

    b4 = parse_bucket_bounds("20-39")
    assert b4 is not None and (b4.lower, b4.upper) == (20, 39)

    b5 = parse_bucket_bounds("240+")
    assert b5 is not None and (b5.lower, b5.upper) == (240, None)

    b6 = parse_bucket_bounds("580 or more")
    assert b6 is not None and (b6.lower, b6.upper) == (580, None)

    b7 = parse_bucket_bounds("", fallback_question="Will Elon Musk post between 120 and 139 tweets Dec 15-22?")
    assert b7 is not None and (b7.lower, b7.upper) == (120, 139)

    b8 = parse_bucket_bounds("", fallback_question="Will Donald Trump post fewer than 40 posts Dec 15-22?")
    assert b8 is not None and (b8.lower, b8.upper) == (0, 39)

    b9 = parse_bucket_bounds("19 or fewer")
    assert b9 is not None and (b9.lower, b9.upper) == (0, 19)

    assert parse_bucket_bounds("Other") is None


def _make_gamma_event(
    labels: list[str],
    *,
    slug: str = "elon-musk-tweets-test",
    end_date: str = "2026-12-22T17:00:00Z",
    fee_rate: float = 0.01,
    fees_enabled: bool = True,
) -> dict[str, Any]:
    markets = []
    for idx, lbl in enumerate(labels):
        markets.append(
            {
                "conditionId": f"0xcid_{idx}",
                "question": f"Will Elon Musk post {lbl} tweets?",
                "groupItemTitle": lbl,
                "outcomes": json.dumps(["Yes", "No"]),
                "clobTokenIds": json.dumps([f"tok_yes_{idx}", f"tok_no_{idx}"]),
                "endDate": end_date,
                "active": True,
                "closed": False,
                "acceptingOrders": True,
                "feesEnabled": fees_enabled,
                "feeSchedule": {"rate": fee_rate, "exponent": 1, "takerOnly": True},
                "volumeNum": 50000.0,
            }
        )
    return {
        "slug": slug,
        "title": "Elon Musk # tweets Test",
        "endDate": end_date,
        "closed": False,
        "markets": markets,
    }


def test_partition_completeness_validation() -> None:
    good_ev = _make_gamma_event(["<20", "20-39", "40-59", "60+"])
    res_ok = parse_and_validate_event_buckets(good_ev)
    assert res_ok.valid is True
    assert len(res_ok.buckets) == 4
    assert [(b.lower, b.upper) for b in res_ok.buckets] == [(0, 19), (20, 39), (40, 59), (60, None)]

    # Gap between 19 and 25
    gap_ev = _make_gamma_event(["<20", "25-39", "40+"])
    res_gap = parse_and_validate_event_buckets(gap_ev)
    assert res_gap.valid is False
    assert "gap" in res_gap.reason

    # Overlap between 0-20 and 20-39
    overlap_ev = _make_gamma_event(["0-20", "20-39", "40+"])
    res_ov = parse_and_validate_event_buckets(overlap_ev)
    assert res_ov.valid is False
    assert "overlap" in res_ov.reason

    # Missing open upper tail
    no_tail_ev = _make_gamma_event(["<20", "20-39", "40-59"])
    res_nt = parse_and_validate_event_buckets(no_tail_ev)
    assert res_nt.valid is False
    assert "missing_open_upper_tail" in res_nt.reason

    # Missing zero lower bound
    no_zero_ev = _make_gamma_event(["20-39", "40-59", "60+"])
    res_nz = parse_and_validate_event_buckets(no_zero_ev)
    assert res_nz.valid is False
    assert "missing_zero_lower_bound" in res_nz.reason

    assert extract_slug_from_market_link(
        "https://polymarket.com/event/elon-musk-of-tweets-december-15-december-22-2026"
    ) == "elon-musk-of-tweets-december-15-december-22-2026"

    aligned_ok, _ = validate_window_alignment(
        tracker_end_utc=datetime(2026, 12, 22, 17, 0, tzinfo=timezone.utc),
        gamma_event=good_ev,
    )
    assert aligned_ok is True

    aligned_bad, reason_bad = validate_window_alignment(
        tracker_end_utc=datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc),
        gamma_event=good_ev,
    )
    assert aligned_bad is False
    assert "end_date_mismatch" in reason_bad


# ---------------------------------------------------------------------------
# 2. Negative Binomial Model + US Eastern Hourly Profile + Tail Behavior
# ---------------------------------------------------------------------------


def test_negbin_normalization_dead_buckets_and_heavier_tails() -> None:
    buckets = [
        CountBucketBounds("<100", 0, 99),
        CountBucketBounds("100-119", 100, 119),
        CountBucketBounds("120-139", 120, 139),
        CountBucketBounds("140-159", 140, 159),
        CountBucketBounds("160-179", 160, 179),
        CountBucketBounds("180-199", 180, 199),
        CountBucketBounds("200-219", 200, 219),
        CountBucketBounds("220+", 220, None),
    ]

    # Current count already 125 -> `<100` and `100-119` are strictly dead!
    probs_nb = compute_negbin_bucket_probabilities(
        current_count=125,
        rem_mean=45.0,
        rem_k=2.5,
        buckets=buckets,
        use_naive_poisson=False,
    )
    probs_pois = compute_negbin_bucket_probabilities(
        current_count=125,
        rem_mean=45.0,
        rem_k=2.5,
        buckets=buckets,
        use_naive_poisson=True,
    )

    assert probs_nb["<100"] == 0.0
    assert probs_nb["100-119"] == 0.0
    assert math.isclose(sum(probs_nb.values()), 1.0, abs_tol=1e-9)
    assert math.isclose(sum(probs_pois.values()), 1.0, abs_tol=1e-9)

    # With overdispersion (k=2.5), Negative Binomial puts strictly MORE probability mass in outer tails than Poisson!
    tail_nb = probs_nb["120-139"] + probs_nb["220+"]
    tail_pois = probs_pois["120-139"] + probs_pois["220+"]
    assert tail_nb > tail_pois, f"Expected NegBin tails ({tail_nb}) > Poisson tails ({tail_pois})"


def test_hourly_profile_calibration_captures_diurnal_and_overdispersion() -> None:
    # Synthesize 25 days of bursty diurnal posts (sleep 01:00-06:00 ET, active daytime, bursty days)
    start = datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc)
    end = start + timedelta(days=25)
    posts: list[datetime] = []
    for d in range(25):
        # Alternate quiet vs bursty days -> clear overdispersion (Var > Mean)
        day_mult = 3 if d % 3 == 0 else 1
        for h_utc in range(24):
            dt = start + timedelta(days=d, hours=h_utc)
            # 06:00-11:00 UTC corresponds to ~01:00-06:00 ET (nighttime sleep)
            cnt = 0 if 6 <= h_utc <= 11 else (2 * day_mult)
            for k in range(cnt):
                posts.append(dt + timedelta(minutes=k * 5))

    prof = calibrate_hourly_profile(posts, tracker_key="synthetic", history_start_utc=start, history_end_utc=end)
    assert prof.sample_posts == len(posts)
    # Daytime ET rate (e.g. 14:00 ET) must be much higher than 03:00 ET sleep hour
    assert prof.weekday_rates[14] > prof.weekday_rates[3] * 3.0
    # Overdispersed days -> daily_dispersion_k should be finite and relatively small (< 15)
    assert prof.daily_dispersion_k < 15.0

    # Walk-forward Brier sanity check runs cleanly and yields valid scores
    cal = evaluate_brier_calibration(posts, tracker_key="synthetic", window_hours=72, bucket_width=20)
    assert cal["windows_evaluated"] > 0
    assert 0.0 <= float(cal["brier_negbin"]) <= 2.0
    assert float(cal["brier_negbin"]) <= float(cal["brier_naive_poisson"]) + 0.05


def test_bayesian_shrinkage_grows_with_elapsed_time() -> None:
    prof = HourlyIntensityProfile(
        tracker_key="elon",
        weekday_rates=[2.0] * 24,
        weekend_rates=[2.0] * 24,
        overall_hourly_rate=2.0,
        daily_dispersion_k=4.0,
    )
    w_start = datetime(2026, 12, 15, 17, 0, tzinfo=timezone.utc)
    w_end = w_start + timedelta(days=7)
    buckets = [CountBucketBounds("<200", 0, 199), CountBucketBounds("200-399", 200, 399), CountBucketBounds("400+", 400, None)]

    # Same 2x observed pace at 10h elapsed vs 120h elapsed -> shrinkage weight must be much higher at 120h
    fc_early = forecast_window(
        profile=prof,
        current_count=40,  # 2x expected (20)
        window_start_utc=w_start,
        window_end_utc=w_end,
        now_utc=w_start + timedelta(hours=10),
        buckets=buckets,
    )
    fc_late = forecast_window(
        profile=prof,
        current_count=480,  # 2x expected (240)
        window_start_utc=w_start,
        window_end_utc=w_end,
        now_utc=w_start + timedelta(hours=120),
        buckets=buckets,
    )
    assert fc_late.shrinkage_weight > fc_early.shrinkage_weight * 2.0
    assert fc_late.pace_multiplier > fc_early.pace_multiplier


# ---------------------------------------------------------------------------
# 3. Orderbook VWAP, Real Gamma FeeSchedule & Kelly Sizing
# ---------------------------------------------------------------------------


def test_gamma_fee_schedule_and_kelly_sizing() -> None:
    r0, e0 = extract_fee_schedule({"feesEnabled": False, "feeSchedule": {"rate": 0.02, "exponent": 1}})
    assert (r0, e0) == (0.0, 1.0)

    r1, e1 = extract_fee_schedule({"feesEnabled": True, "feeSchedule": {"rate": 0.01, "exponent": 1}})
    assert (r1, e1) == (0.01, 1.0)

    # Taker fee at p=0.50 is 0.01 * 0.25 = 0.0025 per share; at p=0.98 is 0.01 * 0.0196 = 0.000196 per share
    fee_mid = compute_taker_fee_usd(100.0, 0.50, fee_rate=0.01, fee_exponent=1.0)
    fee_high = compute_taker_fee_usd(100.0, 0.98, fee_rate=0.01, fee_exponent=1.0)
    assert math.isclose(fee_mid, 0.25, abs_tol=1e-6)
    assert math.isclose(fee_high, 0.0196, abs_tol=1e-6)
    assert fee_high < fee_mid / 10.0

    # Fractional Kelly (0.15x) clamped to [$15, 3% equity = $60]
    stake_high_edge = compute_kelly_stake_usd(
        model_prob=0.80,
        effective_cost_per_share=0.50,
        equity_usd=2000.0,
        kelly_fraction=0.15,
        min_position_usd=15.0,
        max_position_equity_pct=0.03,
    )
    assert stake_high_edge == 60.0  # 0.15 * 0.60 * 2000 = $180 -> clamped to $60

    stake_small_edge = compute_kelly_stake_usd(
        model_prob=0.56,
        effective_cost_per_share=0.50,
        equity_usd=2000.0,
        kelly_fraction=0.15,
        min_position_usd=15.0,
        max_position_equity_pct=0.03,
    )
    # 0.15 * (0.06/0.50) * 2000 = $36.00
    assert math.isclose(stake_small_edge, 36.0, abs_tol=0.01)


def test_simulate_buy_prob_and_dead_no() -> None:
    book = {
        "asks": [
            {"price": "0.40", "size": "120"},
            {"price": "0.42", "size": "200"},
        ],
        "bids": [{"price": "0.39", "size": "150"}],
    }
    q = simulate_buy_tracker(
        book,
        model_prob=0.52,
        target_budget_usd=40.0,
        min_position_usd=15.0,
        min_price=0.15,
        max_price=0.90,
        min_edge=0.06,
        depth_buffer_multiplier=1.5,
        fee_rate=0.01,
    )
    assert q.ok is True
    assert q.net_edge >= 0.06
    assert q.fee_usd > 0.0

    # Deterministic dead NO at $0.985 -> net_roi > 0.8% -> allowed!
    dead_book = {
        "asks": [{"price": "0.985", "size": "200"}],
        "bids": [{"price": "0.980", "size": "200"}],
    }
    q_dead = simulate_buy_tracker(
        dead_book,
        model_prob=1.0,
        target_budget_usd=60.0,
        min_position_usd=15.0,
        min_price=0.01,
        max_price=0.992,
        min_edge=0.06,
        is_dead_deterministic_no=True,
        dead_no_min_net_roi=0.008,
        depth_buffer_multiplier=1.5,
        fee_rate=0.01,
    )
    assert q_dead.ok is True
    assert q_dead.net_roi >= 0.008

    # Sell shares simulation for TRACKER_TP
    sq = simulate_sell_shares({"bids": [{"price": "0.65", "size": "200"}]}, 100.0, fee_rate=0.01)
    assert sq.ok is True
    assert sq.net_bid_per_share < 0.65 and sq.net_bid_per_share > 0.64


# ---------------------------------------------------------------------------
# 4. End-to-End Engine Tests: Stale, Window Edge, RECHECK_3S, Event Cap 6%, TRACKER_TP & Accounting
# ---------------------------------------------------------------------------


class _FakeTrackersClient:
    def __init__(
        self,
        *,
        trackings: list[dict[str, Any]],
        details: dict[str, dict[str, Any]],
        posts_by_handle: dict[str, list[datetime]],
        events_by_slug: dict[str, dict[str, Any]],
        books_initial: dict[str, dict[str, Any]],
        books_recheck: dict[str, dict[str, Any]] | None = None,
        resolutions: dict[str, float] | None = None,
    ) -> None:
        self.trackings = trackings
        self.details = details
        self.posts_by_handle = posts_by_handle
        self.events_by_slug = events_by_slug
        self.books_initial = books_initial
        self.books_recheck = books_recheck if books_recheck is not None else books_initial
        self.resolutions = resolutions or {}
        self.http_429_count = 0

    async def fetch_active_trackings(self) -> list[dict[str, Any]]:
        return self.trackings

    async def fetch_tracking_detail(self, tracking_id: str) -> dict[str, Any] | None:
        return self.details.get(tracking_id)

    async def fetch_user_posts(self, handle: str, *, start_utc: datetime, end_utc: datetime) -> list[datetime]:
        return self.posts_by_handle.get(handle, [])

    async def fetch_gamma_event_by_slug(self, slug: str) -> dict[str, Any] | None:
        return self.events_by_slug.get(slug)

    async def fetch_clob_books_batch(self, token_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {tid: self.books_initial[tid] for tid in token_ids if tid in self.books_initial}

    async def fetch_clob_book(self, token_id: str) -> dict[str, Any] | None:
        return self.books_recheck.get(token_id)

    async def fetch_market_resolution(self, condition_id: str, token_id: str) -> float | None:
        return self.resolutions.get(condition_id)


def _synth_posts(now_utc: datetime, rate_per_hour: float = 1.0, days: int = 30) -> list[datetime]:
    start = now_utc - timedelta(days=days)
    out: list[datetime] = []
    cur = start
    step = timedelta(hours=1.0 / rate_per_hour)
    while cur < now_utc:
        out.append(cur)
        cur += step
    return out


async def _noop_sleep(_sec: float) -> None:
    return None


def test_engine_stale_tracker_and_window_edge_skips(tmp_path: Path) -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        w_start_ok = now - timedelta(hours=48)
        w_end_ok = now + timedelta(hours=72)
        w_start_too_early = now - timedelta(hours=2)  # < 6h elapsed -> SKIP_WINDOW_EDGE
        w_end_too_early = now + timedelta(hours=166)

        ev_stale = _make_gamma_event(["<50", "50-99", "100-149", "150+"], slug="ev-stale", end_date=w_end_ok.strftime("%Y-%m-%dT%H:%M:%SZ"))
        ev_early = _make_gamma_event(["<50", "50-99", "100-149", "150+"], slug="ev-early", end_date=w_end_too_early.strftime("%Y-%m-%dT%H:%M:%SZ"))

        trackings = [
            {
                "id": "tr_stale",
                "title": "Stale Event",
                "startDate": w_start_ok.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endDate": w_end_ok.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "marketLink": "https://polymarket.com/event/ev-stale",
                "user": {"handle": "elonmusk", "platform": "X", "lastSync": (now - timedelta(minutes=35)).strftime("%Y-%m-%dT%H:%M:%SZ")},
            },
            {
                "id": "tr_early",
                "title": "Early Window Event",
                "startDate": w_start_too_early.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endDate": w_end_too_early.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "marketLink": "https://polymarket.com/event/ev-early",
                "user": {"handle": "elonmusk", "platform": "X", "lastSync": (now - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%SZ")},
            },
        ]
        details = {
            "tr_stale": {"id": "tr_stale", "stats": {"total": 45}, "user": trackings[0]["user"]},
            "tr_early": {"id": "tr_early", "stats": {"total": 2}, "user": trackings[1]["user"]},
        }
        books = {f"tok_{s}_{i}": {"asks": [{"price": "0.25", "size": "500"}], "bids": [{"price": "0.24", "size": "500"}]} for s in ("yes", "no") for i in range(4)}

        db = TrackersDB(tmp_path / "sim_trackers.db")
        await db.connect(initial_balance_usd=2000.0)
        cfg = TrackersConfig(db_path=str(tmp_path / "sim_trackers.db"), recheck_delay_seconds=0.0)
        client = _FakeTrackersClient(
            trackings=trackings,
            details=details,
            posts_by_handle={"elonmusk": _synth_posts(now, rate_per_hour=1.0)},
            events_by_slug={"ev-stale": ev_stale, "ev-early": ev_early},
            books_initial=books,
        )
        engine = TrackersEngine(config=cfg, db=db, client=client, sleep_fn=_noop_sleep, now_fn=lambda: now)
        summary = await engine.run_cycle()

        assert summary["events_stale"] == 1
        assert summary["events_window_edge"] == 1
        assert summary["entries_opened"] == 0

        cur = await db.conn.execute("SELECT reason FROM skipped_signals")
        reasons = {r["reason"] for r in await cur.fetchall()}
        assert "SKIP_STALE_TRACKER" in reasons
        assert "SKIP_WINDOW_EDGE" in reasons
        await db.close()

    asyncio.run(_run())


def test_engine_recheck_3s_window_closed_and_event_cap_and_tp_and_accounting(tmp_path: Path) -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        w_start = now - timedelta(hours=100)
        w_end = now + timedelta(hours=20)
        end_iso = w_end.strftime("%Y-%m-%dT%H:%M:%SZ")
        ev = _make_gamma_event(["<60", "60-109", "110-159", "160+"], slug="ev-live", end_date=end_iso)

        trackings = [
            {
                "id": "tr_live",
                "title": "Elon Live",
                "startDate": w_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endDate": end_iso,
                "marketLink": "https://polymarket.com/event/ev-live",
                "user": {"handle": "elonmusk", "platform": "X", "lastSync": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")},
            }
        ]
        # Current count = 100 (expected ~120 final -> `110-159` has high YES prob, `<60` is dead NO)
        details = {"tr_live": {"id": "tr_live", "stats": {"total": 100}, "user": trackings[0]["user"]}}

        # Case A: RECHECK_3S sees edge vanish -> SKIP_WINDOW_CLOSED, 0 positions opened
        books_init = {
            "tok_yes_2": {"asks": [{"price": "0.30", "size": "500"}], "bids": [{"price": "0.29", "size": "500"}]},
            "tok_no_0": {"asks": [{"price": "0.980", "size": "500"}], "bids": [{"price": "0.975", "size": "500"}]},
            "tok_yes_1": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_no_1": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_yes_3": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_no_3": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
        }
        books_vanished = {
            "tok_yes_2": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_no_0": {"asks": [{"price": "0.999", "size": "500"}], "bids": [{"price": "0.995", "size": "500"}]},
        }

        db = TrackersDB(tmp_path / "sim_trackers.db")
        await db.connect(initial_balance_usd=2000.0)
        cfg = TrackersConfig(db_path=str(tmp_path / "sim_trackers.db"), recheck_delay_seconds=3.0)
        sleep_calls: list[float] = []

        async def fake_sleep(sec: float) -> None:
            sleep_calls.append(sec)

        client_vanish = _FakeTrackersClient(
            trackings=trackings,
            details=details,
            posts_by_handle={"elonmusk": _synth_posts(now, rate_per_hour=1.0)},
            events_by_slug={"ev-live": ev},
            books_initial=books_init,
            books_recheck=books_vanished,
        )
        engine = TrackersEngine(config=cfg, db=db, client=client_vanish, sleep_fn=fake_sleep, now_fn=lambda: now)
        s1 = await engine.run_cycle()
        assert s1["entries_opened"] == 0
        assert s1["recheck_closed"] >= 1
        assert 3.0 in sleep_calls

        # Case B: Real persistent edge across 3 buckets -> strict 6% ($120) & max 2 buckets per event cap!
        books_good = dict(books_init)
        books_good["tok_no_3"] = {"asks": [{"price": "0.50", "size": "500"}], "bids": [{"price": "0.49", "size": "500"}]}
        client_good = _FakeTrackersClient(
            trackings=trackings,
            details=details,
            posts_by_handle={"elonmusk": _synth_posts(now, rate_per_hour=1.0)},
            events_by_slug={"ev-live": ev},
            books_initial=books_good,
            books_recheck=books_good,
        )
        engine.client = client_good
        s2 = await engine.run_cycle()
        assert s2["entries_opened"] == 2  # Capped at max_open_buckets_per_event = 2!
        assert s2["accounting_ok"] is True

        open_pos = await db.get_open_positions()
        assert len(open_pos) == 2
        total_ev_cost = sum(float(p["cost_usd"]) for p in open_pos)
        assert total_ev_cost <= 2000.0 * 0.06 + 0.05  # Strict 6% event cap ($120)

        cur_cap = await db.conn.execute("SELECT COUNT(*) AS c FROM skipped_signals WHERE reason = 'SKIP_EVENT_CAP'")
        assert int((await cur_cap.fetchone())["c"]) >= 1

        # Case C: Model-driven TRACKER_TP when pace shifts (p_model_now drops to ~0.50) while bid is $0.85 (>= p_model + 0.03 and >= +5% profit)
        first_pos = open_pos[0]
        # Shift current_count up to 145 -> proj_mean ~ 165 -> `110-159` YES drops sharply while bid stays $0.85!
        tp_details = {"tr_live": {"id": "tr_live", "stats": {"total": 145}, "user": trackings[0]["user"]}}
        tp_books = dict(books_good)
        for p in open_pos:
            tp_books[p["token_id"]] = {
                "asks": [{"price": "0.88", "size": "500"}],
                "bids": [{"price": "0.85", "size": "500"}],
            }
        client_tp = _FakeTrackersClient(
            trackings=trackings,
            details=tp_details,
            posts_by_handle={"elonmusk": _synth_posts(now, rate_per_hour=1.0)},
            events_by_slug={"ev-live": ev},
            books_initial=tp_books,
            books_recheck=tp_books,
        )
        engine.client = client_tp
        s3 = await engine.run_cycle()
        assert s3["take_profits"] >= 1
        assert s3["accounting_ok"] is True

        # Verify trades_log recorded TRACKER_TP cleanly
        cur_tp = await db.conn.execute("SELECT COUNT(*) AS c FROM trades_log WHERE action = 'TRACKER_TP'")
        assert int((await cur_tp.fetchone())["c"]) >= 1

        # Case D: Resolve remaining open positions and verify double-entry accounting
        rem_open = await db.get_open_positions()
        res_map = {p["condition_id"]: 1.0 for p in rem_open}
        client_tp.resolutions = res_map
        s4 = await engine.run_cycle()
        assert s4["resolved"] == len(rem_open)
        acct = await db.check_accounting()
        assert acct["accounting_ok"] is True
        assert abs(acct["drift_usd"]) < 1e-3

        # Verify tracker_snapshots persisted
        cur_sn = await db.conn.execute("SELECT COUNT(*) AS c FROM tracker_snapshots WHERE event_slug = 'ev-live'")
        assert int((await cur_sn.fetchone())["c"]) >= 1
        await db.close()

    asyncio.run(_run())


def test_engine_kill_switch_drawdown_and_api_errors(tmp_path: Path) -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        db = TrackersDB(tmp_path / "ks.db")
        await db.connect(initial_balance_usd=2000.0)
        cfg = TrackersConfig(db_path=str(tmp_path / "ks.db"), recheck_delay_seconds=0.0)

        class _FailingClient(_FakeTrackersClient):
            async def fetch_active_trackings(self) -> list[dict[str, Any]]:
                raise RuntimeError("xtracker timeout")

        client = _FailingClient(
            trackings=[],
            details={},
            posts_by_handle={},
            events_by_slug={},
            books_initial={},
        )
        engine = TrackersEngine(config=cfg, db=db, client=client, sleep_fn=_noop_sleep, now_fn=lambda: now)
        for _ in range(10):
            with pytest.raises(RuntimeError):
                await engine.run_cycle()

        st = await db.get_bot_state()
        assert int(st["is_active"]) == 0
        assert "KILL_SWITCH_API_ERRORS" in str(st["pause_reason"])

        # Re-enable and simulate -11% daily loss
        await db.set_bot_active(True, None)
        engine._consecutive_api_errors = 0
        await db.conn.execute("UPDATE bots_state SET cash_usd = 1780.0 WHERE bot_id = 'poly_trackers'")
        await db.conn.commit()
        client_ok = _FakeTrackersClient(
            trackings=[], details={}, posts_by_handle={}, events_by_slug={}, books_initial={}
        )
        engine.client = client_ok
        await engine.run_cycle()
        st2 = await db.get_bot_state()
        assert int(st2["is_active"]) == 0
        assert "KILL_SWITCH_DAILY_LOSS" in str(st2["pause_reason"])
        await db.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. P1 Guards: 120m SKIP_WINDOW_EDGE (DEAD_NO exempt), Anti-Correlation 1 PROB / 3%, 30m TP Cooldown
# ---------------------------------------------------------------------------


def test_window_edge_120m_blocks_prob_at_40m_but_allows_deterministic_dead_no(tmp_path: Path) -> None:
    """At 40m remaining (< 120m), PROB entries MUST be blocked with SKIP_WINDOW_EDGE,
    while 100% deterministic DEAD_NO (N_now > U) remains allowed."""
    async def _run() -> None:
        now = datetime(2026, 12, 20, 16, 20, tzinfo=timezone.utc)
        w_start = now - timedelta(hours=47, minutes=20)
        w_end = now + timedelta(minutes=40)  # 40 min left < 120 min!
        end_iso = w_end.strftime("%Y-%m-%dT%H:%M:%SZ")
        ev = _make_gamma_event(["<90", "90-114", "115-139", "140+"], slug="elon-40m-tail", end_date=end_iso)

        trackings = [
            {
                "id": "tr_40m",
                "title": "Elon 40m Tail",
                "startDate": w_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endDate": end_iso,
                "marketLink": "https://polymarket.com/event/elon-40m-tail",
                "user": {
                    "handle": "elonmusk",
                    "platform": "X",
                    "lastSync": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            }
        ]
        # Current count = 110 -> `<90` (upper=89) is 100% DEAD_NO; `90-114` & `115-139` are PROB
        details = {"tr_40m": {"id": "tr_40m", "stats": {"total": 110}, "user": trackings[0]["user"]}}
        books = {
            "tok_no_0": {"asks": [{"price": "0.980", "size": "500"}], "bids": [{"price": "0.975", "size": "500"}]},
            "tok_yes_1": {"asks": [{"price": "0.30", "size": "500"}], "bids": [{"price": "0.29", "size": "500"}]},
            "tok_no_1": {"asks": [{"price": "0.30", "size": "500"}], "bids": [{"price": "0.29", "size": "500"}]},
            "tok_yes_2": {"asks": [{"price": "0.30", "size": "500"}], "bids": [{"price": "0.29", "size": "500"}]},
            "tok_no_2": {"asks": [{"price": "0.30", "size": "500"}], "bids": [{"price": "0.29", "size": "500"}]},
            "tok_yes_3": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_no_3": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
        }

        cfg = TrackersConfig.from_file(Path(__file__).resolve().parent.parent / "config.json")
        assert cfg.min_minutes_remaining == 120.0
        assert cfg.max_open_positions_per_event == 1
        assert cfg.max_event_exposure_pct == 0.03
        assert cfg.tp_event_cooldown_minutes == 30.0
        cfg.db_path = str(tmp_path / "tail.db")
        cfg.recheck_delay_seconds = 0.0

        db = TrackersDB(cfg.db_path)
        await db.connect(initial_balance_usd=2000.0)
        client = _FakeTrackersClient(
            trackings=trackings,
            details=details,
            posts_by_handle={"elonmusk": _synth_posts(now, rate_per_hour=2.2)},
            events_by_slug={"elon-40m-tail": ev},
            books_initial=books,
        )
        engine = TrackersEngine(config=cfg, db=db, client=client, sleep_fn=_noop_sleep, now_fn=lambda: now)
        summary = await engine.run_cycle()

        assert summary["events_window_edge"] == 1
        open_pos = await db.get_open_positions()
        # Strictly ONLY the deterministic DEAD_NO (`<90`) opened — ZERO PROB bets at 40m remaining!
        assert len(open_pos) == 1
        assert open_pos[0]["entry_kind"] == "DEAD_NO"
        assert open_pos[0]["bucket_label"] == "<90"

        cur = await db.conn.execute("SELECT reason FROM skipped_signals WHERE event_slug = 'elon-40m-tail'")
        reasons = {r["reason"] for r in await cur.fetchall()}
        assert "SKIP_WINDOW_EDGE" in reasons
        await db.close()

    asyncio.run(_run())


def test_anti_correlation_blocks_double_prob_buckets_and_post_tp_cooldown_blocks_reentry(tmp_path: Path) -> None:
    """Reproduces #5/#6 -> TRACKER_TP -> #7/#8 (90-114 YES + 115-139 NO) incident:
    1) Never opens two correlated PROB buckets on the same event (max 1 PROB, max 3% = $60);
    2) After TRACKER_TP, re-entry on same event_slug is blocked for 30m with SKIP_EVENT_COOLDOWN
       (both in the same cycle and after restart) and allowed again after 31m."""
    async def _run() -> None:
        clock = [datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)]
        w_start = clock[0] - timedelta(hours=36)
        w_end = clock[0] + timedelta(hours=12)  # 720m remaining (> 120m)
        end_iso = w_end.strftime("%Y-%m-%dT%H:%M:%SZ")
        ev = _make_gamma_event(["<90", "90-114", "115-139", "140+"], slug="elon-corr-test", end_date=end_iso)

        def _make_trackings(now_dt: datetime) -> list[dict[str, Any]]:
            return [
                {
                    "id": "tr_corr",
                    "title": "Elon Corr Test",
                    "startDate": w_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "endDate": end_iso,
                    "marketLink": "https://polymarket.com/event/elon-corr-test",
                    "user": {
                        "handle": "elonmusk",
                        "platform": "X",
                        "lastSync": (now_dt - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    },
                }
            ]

        # Count = 85 -> `<90` is NOT dead yet (upper=89), proj ~ 109 -> BOTH `90-114 YES` & `115-139 NO` look attractive!
        tr0 = _make_trackings(clock[0])
        details0 = {"tr_corr": {"id": "tr_corr", "stats": {"total": 85}, "user": tr0[0]["user"]}}
        books_corr = {
            "tok_yes_0": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_no_0": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            # Two correlated buckets around the 114/115 boundary: BOTH priced cheap so both have strong +edge!
            "tok_yes_1": {"asks": [{"price": "0.35", "size": "500"}], "bids": [{"price": "0.34", "size": "500"}]},
            "tok_no_1": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_yes_2": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_no_2": {"asks": [{"price": "0.45", "size": "500"}], "bids": [{"price": "0.44", "size": "500"}]},
            "tok_yes_3": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
            "tok_no_3": {"asks": [{"price": "0.95", "size": "500"}], "bids": [{"price": "0.94", "size": "500"}]},
        }

        cfg = TrackersConfig(db_path=str(tmp_path / "corr.db"), recheck_delay_seconds=0.0)
        db = TrackersDB(cfg.db_path)
        await db.connect(initial_balance_usd=2000.0)
        posts = _synth_posts(clock[0], rate_per_hour=2.0)

        client1 = _FakeTrackersClient(
            trackings=tr0,
            details=details0,
            posts_by_handle={"elonmusk": posts},
            events_by_slug={"elon-corr-test": ev},
            books_initial=books_corr,
        )
        engine = TrackersEngine(config=cfg, db=db, client=client1, sleep_fn=_noop_sleep, now_fn=lambda: clock[0])
        s1 = await engine.run_cycle()

        # Strictly ONLY 1 PROB position opened (<= 3.0% = $60), NEVER both `90-114 YES` & `115-139 NO`!
        assert s1["entries_opened"] == 1
        open_pos = await db.get_open_positions()
        assert len(open_pos) == 1
        assert float(open_pos[0]["cost_usd"]) <= 2000.0 * 0.03 + 0.05
        cur_cap = await db.conn.execute(
            "SELECT COUNT(*) AS c FROM skipped_signals WHERE reason = 'SKIP_EVENT_CAP' AND event_slug = 'elon-corr-test'"
        )
        assert int((await cur_cap.fetchone())["c"]) >= 1

        # Now trigger TRACKER_TP at +5 min AND keep another bucket with strong +edge in the SAME cycle!
        clock[0] = clock[0] + timedelta(minutes=5)
        tr_tp = _make_trackings(clock[0])
        details_tp = {"tr_corr": {"id": "tr_corr", "stats": {"total": 85}, "user": tr_tp[0]["user"]}}
        books_tp = dict(books_corr)
        opened_tok = str(open_pos[0]["token_id"])
        # Push bid on the open position to $0.90 so TRACKER_TP triggers immediately!
        books_tp[opened_tok] = {"asks": [{"price": "0.92", "size": "500"}], "bids": [{"price": "0.90", "size": "500"}]}
        client_tp = _FakeTrackersClient(
            trackings=tr_tp,
            details=details_tp,
            posts_by_handle={"elonmusk": posts},
            events_by_slug={"elon-corr-test": ev},
            books_initial=books_tp,
        )
        engine.client = client_tp
        s_tp = await engine.run_cycle()
        assert s_tp["take_profits"] == 1
        # CRITICAL: ZERO immediate flip-flop re-entry in the same cycle!
        assert s_tp["entries_opened"] == 0
        assert await db.get_open_positions() == []

        cur_cd = await db.conn.execute(
            "SELECT COUNT(*) AS c FROM skipped_signals WHERE reason = 'SKIP_EVENT_COOLDOWN' AND event_slug = 'elon-corr-test'"
        )
        assert int((await cur_cd.fetchone())["c"]) >= 1

        # Simulate container restart +10 min later (10m < 30m cooldown): fresh engine reads DB and STILL blocks!
        clock[0] = clock[0] + timedelta(minutes=10)
        tr_10m = _make_trackings(clock[0])
        client_10m = _FakeTrackersClient(
            trackings=tr_10m,
            details={"tr_corr": {"id": "tr_corr", "stats": {"total": 85}, "user": tr_10m[0]["user"]}},
            posts_by_handle={"elonmusk": posts},
            events_by_slug={"elon-corr-test": ev},
            books_initial=books_corr,
        )
        engine_restarted = TrackersEngine(
            config=cfg, db=db, client=client_10m, sleep_fn=_noop_sleep, now_fn=lambda: clock[0]
        )
        s_10m = await engine_restarted.run_cycle()
        assert s_10m["entries_opened"] == 0
        assert await db.get_open_positions() == []

        # Advance +21 min (total 31m >= 30m cooldown): entry is ALLOWED again!
        clock[0] = clock[0] + timedelta(minutes=21)
        tr_31m = _make_trackings(clock[0])
        client_31m = _FakeTrackersClient(
            trackings=tr_31m,
            details={"tr_corr": {"id": "tr_corr", "stats": {"total": 85}, "user": tr_31m[0]["user"]}},
            posts_by_handle={"elonmusk": posts},
            events_by_slug={"elon-corr-test": ev},
            books_initial=books_corr,
        )
        engine_restarted.client = client_31m
        s_31m = await engine_restarted.run_cycle()
        assert s_31m["entries_opened"] == 1
        assert len(await db.get_open_positions()) == 1
        await db.close()

    asyncio.run(_run())


def test_shelf_pause_skips_scanning_and_preserves_pause_reason(tmp_path: Path) -> None:
    """SHELF pause: is_active=0 makes 0 XTracker scans, 0 entries, and never overwrites SHELF pause_reason."""

    async def _run() -> None:
        cfg = TrackersConfig(db_path=str(tmp_path / "shelf_trackers.db"))
        db = TrackersDB(cfg.db_path)
        await db.connect(initial_balance_usd=2000.0)
        shelf_reason = "SHELF: control audit 2026-12-24 (negative EV)"
        await db.set_bot_active(False, shelf_reason)
        # Simulate passive drawdown below max_drawdown_pct while SHELFed
        await db.conn.execute(
            "UPDATE bots_state SET cash_usd = 1600.0, peak_equity_usd = 2000.0 WHERE bot_id = ?",
            (cfg.bot_id,),
        )
        await db.conn.commit()

        client = _FakeTrackersClient(trackings=[], details={}, posts_by_handle={}, events_by_slug={}, books_initial={})
        called = {"trackings": 0}

        async def _fail_fetch():
            called["trackings"] += 1
            raise AssertionError("fetch_active_trackings must not run while SHELF paused")

        client.fetch_active_trackings = _fail_fetch  # type: ignore[method-assign]
        engine = TrackersEngine(config=cfg, db=db, client=client, sleep_fn=_noop_sleep)
        summary = await engine.run_cycle()

        assert called["trackings"] == 0
        assert summary["entries_opened"] == 0
        assert summary["equity_usd"] == 1600.0
        st = await db.get_bot_state()
        assert int(st["is_active"]) == 0
        assert st["pause_reason"] == shelf_reason
        await db.close()

    asyncio.run(_run())



