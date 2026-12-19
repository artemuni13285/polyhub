"""Exact multi-level CLOB VWAP orderbook math and Gamma feeSchedule taker fees for multi-leg arbitrage."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence


@dataclass(slots=True)
class OrderLevel:
    price: float
    size: float


@dataclass(slots=True)
class LegSpec:
    condition_id: str
    event_slug: str
    event_title: str
    question: str
    outcome: str
    side: str  # "YES" or "NO"
    token_id: str
    end_date: str
    fee_rate: float
    fee_exponent: float = 1.0


@dataclass(slots=True)
class LegBuyWalk:
    ok: bool
    reason: str
    shares: float
    vwap: float | None
    effective_price: float | None
    best_ask: float | None
    trade_usd: float
    fee_usd: float
    cost_usd: float
    eligible_depth_shares: float
    eligible_depth_usd: float
    levels_used: int


@dataclass(slots=True)
class LegSellWalk:
    ok: bool
    reason: str
    shares: float
    vwap: float | None
    best_bid: float | None
    gross_usd: float
    fee_usd: float
    net_payout_usd: float
    available_shares: float
    levels_used: int


@dataclass(slots=True)
class BundleQuote:
    ok: bool
    skip_reason: str  # "" when ok, else SKIP_LIQUIDITY | SKIP_EDGE | SKIP_EXPOSURE
    detail: str
    shares: float
    cost_per_set: float
    vwap_per_set: float
    fee_per_set: float
    net_edge: float
    apy_pct: float
    days_to_expiry: float
    total_cost_usd: float
    total_fee_usd: float
    min_depth_usd: float
    min_depth_ratio: float
    legs: list[tuple[LegSpec, LegBuyWalk]]


def extract_fee_schedule(
    market: Mapping[str, Any],
    default_rate: float = 0.01,
    default_exponent: float = 1.0,
) -> tuple[float, float]:
    """Extract Polymarket Gamma `feeSchedule` (rate, exponent) for exact CLOB taker fees.

    - When `feesEnabled` is explicitly False -> `(0.0, 1.0)`.
    - When `feeSchedule` dict/JSON has `rate` -> `(float(rate), float(exponent or 1.0))`.
    - When `takerBaseFee` / `feeRateBps` is in `(0, 1000)` -> `(bps / 10000, 1.0)`.
    - Otherwise falls back to conservative `(default_rate, default_exponent)`.
    """
    if market.get("feesEnabled") is False:
        return 0.0, 1.0

    fs = market.get("feeSchedule")
    if isinstance(fs, str) and fs.strip():
        try:
            fs = json.loads(fs)
        except json.JSONDecodeError:
            fs = None

    if isinstance(fs, Mapping) and fs.get("rate") is not None:
        try:
            rate = float(fs["rate"])
            exp = float(fs.get("exponent", 1.0))
            if rate >= 0.0 and exp >= 0.0:
                return rate, exp
        except (TypeError, ValueError):
            pass

    for bps_key in ("takerBaseFee", "feeRateBps", "fee_rate_bps"):
        raw_bps = market.get(bps_key)
        if raw_bps is not None:
            try:
                bps = float(raw_bps)
                if 0.0 < bps < 1000.0:
                    return bps / 10_000.0, 1.0
            except (TypeError, ValueError):
                pass

    return max(0.0, float(default_rate)), max(0.0, float(default_exponent))


def calc_fee_per_share(price: float, rate: float, exponent: float = 1.0) -> float:
    """Polymarket CLOB V2/V3 taker fee per share: `rate * (p * (1 - p)) ** exponent`."""
    p = max(0.0, min(1.0, float(price)))
    r = max(0.0, float(rate))
    if r <= 0.0 or p <= 0.0 or p >= 1.0:
        return 0.0
    exp = max(0.0, float(exponent))
    return r * ((p * (1.0 - p)) ** exp)


def parse_levels(raw_levels: Iterable[Mapping[str, Any]] | None, *, ascending: bool) -> list[OrderLevel]:
    """Parse CLOB orderbook levels and explicitly sort (asks ascending, bids descending)."""
    levels: list[OrderLevel] = []
    for item in raw_levels or []:
        if not isinstance(item, Mapping):
            continue
        try:
            price = float(item["price"])
            size = float(item["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0.0 < price < 1.0 and size > 0.0:
            levels.append(OrderLevel(price=price, size=size))
    levels.sort(key=lambda lvl: lvl.price, reverse=not ascending)
    return levels


def simulate_buy_shares(
    book: Mapping[str, Any] | None,
    shares: float,
    *,
    fee_rate: float = 0.01,
    fee_exponent: float = 1.0,
    max_ask_slippage_abs: float | None = 0.03,
) -> LegBuyWalk:
    """Walk sorted asks to buy an exact number of `shares` with per-level Gamma taker fees."""
    if not book or shares <= 0.0:
        return LegBuyWalk(
            ok=False,
            reason="empty_book_or_invalid_shares",
            shares=0.0,
            vwap=None,
            effective_price=None,
            best_ask=None,
            trade_usd=0.0,
            fee_usd=0.0,
            cost_usd=0.0,
            eligible_depth_shares=0.0,
            eligible_depth_usd=0.0,
            levels_used=0,
        )

    asks = parse_levels(book.get("asks"), ascending=True)
    if not asks:
        return LegBuyWalk(
            ok=False,
            reason="empty_asks",
            shares=0.0,
            vwap=None,
            effective_price=None,
            best_ask=None,
            trade_usd=0.0,
            fee_usd=0.0,
            cost_usd=0.0,
            eligible_depth_shares=0.0,
            eligible_depth_usd=0.0,
            levels_used=0,
        )

    best_ask = asks[0].price
    if max_ask_slippage_abs is not None:
        cap = best_ask + max_ask_slippage_abs + 1e-9
        eligible = [lvl for lvl in asks if lvl.price <= cap]
    else:
        eligible = asks

    elig_shares = sum(lvl.size for lvl in eligible)
    elig_usd = sum(lvl.price * lvl.size for lvl in eligible)
    if elig_shares + 1e-6 < shares:
        return LegBuyWalk(
            ok=False,
            reason=f"insufficient_ask_shares (avail={elig_shares:.2f} < need={shares:.2f})",
            shares=0.0,
            vwap=None,
            effective_price=None,
            best_ask=best_ask,
            trade_usd=0.0,
            fee_usd=0.0,
            cost_usd=0.0,
            eligible_depth_shares=elig_shares,
            eligible_depth_usd=elig_usd,
            levels_used=0,
        )

    remaining = float(shares)
    trade_usd = 0.0
    fee_usd = 0.0
    levels_used = 0
    for lvl in eligible:
        if remaining <= 1e-9:
            break
        take = min(remaining, lvl.size)
        trade_usd += take * lvl.price
        fee_usd += take * calc_fee_per_share(lvl.price, fee_rate, fee_exponent)
        remaining -= take
        levels_used += 1

    if remaining > 1e-6:
        return LegBuyWalk(
            ok=False,
            reason="insufficient_ask_fill",
            shares=0.0,
            vwap=None,
            effective_price=None,
            best_ask=best_ask,
            trade_usd=0.0,
            fee_usd=0.0,
            cost_usd=0.0,
            eligible_depth_shares=elig_shares,
            eligible_depth_usd=elig_usd,
            levels_used=levels_used,
        )

    cost_usd = trade_usd + fee_usd
    vwap = trade_usd / float(shares)
    effective_price = cost_usd / float(shares)
    return LegBuyWalk(
        ok=True,
        reason="ok",
        shares=float(shares),
        vwap=vwap,
        effective_price=effective_price,
        best_ask=best_ask,
        trade_usd=trade_usd,
        fee_usd=fee_usd,
        cost_usd=cost_usd,
        eligible_depth_shares=elig_shares,
        eligible_depth_usd=elig_usd,
        levels_used=levels_used,
    )


def simulate_sell_shares(
    book: Mapping[str, Any] | None,
    shares: float,
    *,
    fee_rate: float = 0.01,
    fee_exponent: float = 1.0,
) -> LegSellWalk:
    """Walk sorted bids downwards to sell an exact number of `shares` with Gamma taker fees."""
    if not book or shares <= 0.0:
        return LegSellWalk(
            ok=False,
            reason="empty_book_or_invalid_shares",
            shares=0.0,
            vwap=None,
            best_bid=None,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=0.0,
            levels_used=0,
        )

    bids = parse_levels(book.get("bids"), ascending=False)
    if not bids:
        return LegSellWalk(
            ok=False,
            reason="empty_bids",
            shares=0.0,
            vwap=None,
            best_bid=None,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=0.0,
            levels_used=0,
        )

    best_bid = bids[0].price
    avail = sum(lvl.size for lvl in bids)
    if avail + 1e-6 < shares:
        return LegSellWalk(
            ok=False,
            reason=f"insufficient_bid_shares (avail={avail:.2f} < need={shares:.2f})",
            shares=0.0,
            vwap=None,
            best_bid=best_bid,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=avail,
            levels_used=0,
        )

    remaining = float(shares)
    gross_usd = 0.0
    fee_usd = 0.0
    levels_used = 0
    for lvl in bids:
        if remaining <= 1e-9:
            break
        take = min(remaining, lvl.size)
        gross_usd += take * lvl.price
        fee_usd += take * calc_fee_per_share(lvl.price, fee_rate, fee_exponent)
        remaining -= take
        levels_used += 1

    if remaining > 1e-6 or gross_usd <= 0.0:
        return LegSellWalk(
            ok=False,
            reason="insufficient_bid_fill",
            shares=0.0,
            vwap=None,
            best_bid=best_bid,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=avail,
            levels_used=levels_used,
        )

    vwap = gross_usd / float(shares)
    net_payout_usd = max(0.0, gross_usd - fee_usd)
    return LegSellWalk(
        ok=True,
        reason="ok",
        shares=float(shares),
        vwap=vwap,
        best_bid=best_bid,
        gross_usd=gross_usd,
        fee_usd=fee_usd,
        net_payout_usd=net_payout_usd,
        available_shares=avail,
        levels_used=levels_used,
    )


def calc_apy_pct(cost_per_set: float, days_to_expiry: float) -> float:
    """Compute annualized yield percentage for guaranteed `$1.00` minimum payout per set."""
    if cost_per_set <= 0.0 or cost_per_set >= 1.0:
        return 0.0
    net_edge = 1.0 - cost_per_set
    eff_days = max(float(days_to_expiry), 1.0 / 24.0)
    return (net_edge / cost_per_set) * (365.0 / eff_days) * 100.0


def passes_edge_threshold(
    cost_per_set: float,
    days_to_expiry: float,
    *,
    max_cost_per_set_short: float = 0.985,
    short_horizon_days: float = 7.0,
    min_edge_long: float = 0.025,
    min_apy_long_pct: float = 40.0,
) -> tuple[bool, float, float]:
    """Return `(passed, net_edge, apy_pct)` applying horizon-aware edge / APY rules.

    - Always requires `cost_per_set <= max_cost_per_set_short` (default `0.985`, >= 1.5% net edge).
    - For `days_to_expiry > short_horizon_days` (`8..30` days), additionally requires
      `net_edge >= min_edge_long` (default `2.5%`) OR `apy_pct >= min_apy_long_pct` (default `40%`).
    """
    net_edge = 1.0 - cost_per_set
    apy_pct = calc_apy_pct(cost_per_set, days_to_expiry)
    if cost_per_set > max_cost_per_set_short + 1e-9:
        return False, net_edge, apy_pct
    if days_to_expiry > short_horizon_days:
        if net_edge + 1e-9 < min_edge_long and apy_pct + 1e-9 < min_apy_long_pct:
            return False, net_edge, apy_pct
    return True, net_edge, apy_pct


def evaluate_arb_bundle(
    legs: Sequence[LegSpec],
    books_by_token: Mapping[str, Mapping[str, Any] | None],
    *,
    days_to_expiry: float,
    budget_cap_usd: float,
    min_bundle_usd: float = 10.0,
    depth_buffer_multiplier: float = 1.5,
    max_leg_slippage_abs: float = 0.03,
    max_cost_per_set_short: float = 0.985,
    short_horizon_days: float = 7.0,
    min_edge_long: float = 0.025,
    min_apy_long_pct: float = 40.0,
) -> BundleQuote:
    """Evaluate an equal-share multi-leg arbitrage bundle against live CLOB books.

    Guarantees:
    - Every leg buys the EXACT same number of shares `Q`.
    - Exact multi-level VWAP + per-leg Gamma `feeSchedule` taker fees.
    - Every leg's eligible ask depth covers entry by `>= depth_buffer_multiplier` (1.5x).
    - Total bundle cost is in `[min_bundle_usd, budget_cap_usd]`.
    - Horizon-aware edge/APY requirement is strictly met at the final executable `Q`.
    """
    if not legs:
        return BundleQuote(
            ok=False,
            skip_reason="SKIP_LIQUIDITY",
            detail="empty_legs",
            shares=0.0,
            cost_per_set=0.0,
            vwap_per_set=0.0,
            fee_per_set=0.0,
            net_edge=0.0,
            apy_pct=0.0,
            days_to_expiry=days_to_expiry,
            total_cost_usd=0.0,
            total_fee_usd=0.0,
            min_depth_usd=0.0,
            min_depth_ratio=0.0,
            legs=[],
        )

    if budget_cap_usd + 1e-6 < min_bundle_usd:
        return BundleQuote(
            ok=False,
            skip_reason="SKIP_EXPOSURE",
            detail=f"budget_cap=${budget_cap_usd:.2f}<min=${min_bundle_usd:.2f}",
            shares=0.0,
            cost_per_set=0.0,
            vwap_per_set=0.0,
            fee_per_set=0.0,
            net_edge=0.0,
            apy_pct=0.0,
            days_to_expiry=days_to_expiry,
            total_cost_usd=0.0,
            total_fee_usd=0.0,
            min_depth_usd=0.0,
            min_depth_ratio=0.0,
            legs=[],
        )

    # 1. Inspect top-of-book and eligible depth across all legs
    top_cost_per_set = 0.0
    top_vwap_per_set = 0.0
    top_fee_per_set = 0.0
    min_elig_shares = float("inf")
    min_elig_usd = float("inf")

    for leg in legs:
        book = books_by_token.get(leg.token_id)
        asks = parse_levels(book.get("asks") if book else None, ascending=True)
        if not asks:
            return BundleQuote(
                ok=False,
                skip_reason="SKIP_LIQUIDITY",
                detail=f"empty_asks:{leg.token_id[:12]}",
                shares=0.0,
                cost_per_set=0.0,
                vwap_per_set=0.0,
                fee_per_set=0.0,
                net_edge=0.0,
                apy_pct=0.0,
                days_to_expiry=days_to_expiry,
                total_cost_usd=0.0,
                total_fee_usd=0.0,
                min_depth_usd=0.0,
                min_depth_ratio=0.0,
                legs=[],
            )
        best_ask = asks[0].price
        fps = calc_fee_per_share(best_ask, leg.fee_rate, leg.fee_exponent)
        top_vwap_per_set += best_ask
        top_fee_per_set += fps
        top_cost_per_set += best_ask + fps

        cap = best_ask + max_leg_slippage_abs + 1e-9
        elig = [lvl for lvl in asks if lvl.price <= cap]
        e_sh = sum(lvl.size for lvl in elig)
        e_usd = sum(lvl.price * lvl.size for lvl in elig)
        min_elig_shares = min(min_elig_shares, e_sh)
        min_elig_usd = min(min_elig_usd, e_usd)

    # Quick top-of-book edge gate (if even 1 share at best ask doesn't clear threshold, multi-level VWAP won't either)
    top_ok, top_edge, top_apy = passes_edge_threshold(
        top_cost_per_set,
        days_to_expiry,
        max_cost_per_set_short=max_cost_per_set_short,
        short_horizon_days=short_horizon_days,
        min_edge_long=min_edge_long,
        min_apy_long_pct=min_apy_long_pct,
    )
    if not top_ok:
        return BundleQuote(
            ok=False,
            skip_reason="SKIP_EDGE",
            detail=(
                f"top_cost={top_cost_per_set:.4f};edge={top_edge * 100:.2f}%;"
                f"apy={top_apy:.1f}%;days={days_to_expiry:.1f}"
            ),
            shares=0.0,
            cost_per_set=round(top_cost_per_set, 6),
            vwap_per_set=round(top_vwap_per_set, 6),
            fee_per_set=round(top_fee_per_set, 6),
            net_edge=round(top_edge, 6),
            apy_pct=round(top_apy, 2),
            days_to_expiry=days_to_expiry,
            total_cost_usd=0.0,
            total_fee_usd=0.0,
            min_depth_usd=round(min_elig_usd if min_elig_usd < float("inf") else 0.0, 2),
            min_depth_ratio=0.0,
            legs=[],
        )

    # 2. Compute maximum shares bounded by 1.5x depth buffer across ALL legs AND capital budget
    buf = max(1.0, float(depth_buffer_multiplier))
    max_shares_depth = min_elig_shares / buf
    max_shares_budget = budget_cap_usd / max(top_cost_per_set, 0.01)
    q_hi = min(max_shares_depth, max_shares_budget)
    q_min = min_bundle_usd / max(max_cost_per_set_short, 0.01)

    if q_hi + 1e-6 < q_min:
        return BundleQuote(
            ok=False,
            skip_reason="SKIP_LIQUIDITY",
            detail=(
                f"thin_book:min_elig_sh={min_elig_shares:.2f};max_q={max_shares_depth:.2f}<q_min={q_min:.2f};"
                f"min_depth=${min_elig_usd:.2f}"
            ),
            shares=0.0,
            cost_per_set=round(top_cost_per_set, 6),
            vwap_per_set=round(top_vwap_per_set, 6),
            fee_per_set=round(top_fee_per_set, 6),
            net_edge=round(top_edge, 6),
            apy_pct=round(top_apy, 2),
            days_to_expiry=days_to_expiry,
            total_cost_usd=0.0,
            total_fee_usd=0.0,
            min_depth_usd=round(min_elig_usd, 2),
            min_depth_ratio=round(min_elig_shares / max(q_min, 1e-6), 2),
            legs=[],
        )

    def _walk_at(q: float) -> tuple[bool, float, float, float, float, float, list[tuple[LegSpec, LegBuyWalk]]]:
        walks: list[tuple[LegSpec, LegBuyWalk]] = []
        tot_cost = 0.0
        tot_trade = 0.0
        tot_fee = 0.0
        min_ratio = float("inf")
        for leg in legs:
            w = simulate_buy_shares(
                books_by_token.get(leg.token_id),
                q,
                fee_rate=leg.fee_rate,
                fee_exponent=leg.fee_exponent,
                max_ask_slippage_abs=max_leg_slippage_abs,
            )
            if not w.ok:
                return False, 0.0, 0.0, 0.0, 0.0, 0.0, []
            ratio = w.eligible_depth_shares / max(q, 1e-9)
            if ratio + 1e-6 < buf:
                return False, 0.0, 0.0, 0.0, 0.0, 0.0, []
            min_ratio = min(min_ratio, ratio)
            tot_cost += w.cost_usd
            tot_trade += w.trade_usd
            tot_fee += w.fee_usd
            walks.append((leg, w))
        return True, tot_cost / q, tot_trade / q, tot_fee / q, tot_cost, min_ratio, walks

    # Adjust q_hi if multi-level slippage pushes total_cost slightly above budget_cap_usd
    for _ in range(3):
        ok_hi, cps_hi, _, _, tot_hi, _, _ = _walk_at(q_hi)
        if ok_hi and tot_hi > budget_cap_usd + 1e-4:
            q_hi = min(max_shares_depth, (budget_cap_usd - 1e-4) / max(cps_hi, 0.01))
        else:
            break

    if q_hi + 1e-6 < q_min:
        return BundleQuote(
            ok=False,
            skip_reason="SKIP_LIQUIDITY",
            detail=f"budget_or_depth_too_small:q_hi={q_hi:.2f}<q_min={q_min:.2f}",
            shares=0.0,
            cost_per_set=round(top_cost_per_set, 6),
            vwap_per_set=round(top_vwap_per_set, 6),
            fee_per_set=round(top_fee_per_set, 6),
            net_edge=round(top_edge, 6),
            apy_pct=round(top_apy, 2),
            days_to_expiry=days_to_expiry,
            total_cost_usd=0.0,
            total_fee_usd=0.0,
            min_depth_usd=round(min_elig_usd, 2),
            min_depth_ratio=0.0,
            legs=[],
        )

    # Check if q_hi already passes edge/APY threshold
    ok_hi, cps_hi, vps_hi, fps_hi, tot_hi, ratio_hi, walks_hi = _walk_at(q_hi)
    if ok_hi and tot_hi >= min_bundle_usd - 1e-4 and tot_hi <= budget_cap_usd + 1e-4:
        edge_ok, edge_hi, apy_hi = passes_edge_threshold(
            cps_hi,
            days_to_expiry,
            max_cost_per_set_short=max_cost_per_set_short,
            short_horizon_days=short_horizon_days,
            min_edge_long=min_edge_long,
            min_apy_long_pct=min_apy_long_pct,
        )
        if edge_ok:
            return BundleQuote(
                ok=True,
                skip_reason="",
                detail="ok",
                shares=round(q_hi, 6),
                cost_per_set=round(cps_hi, 6),
                vwap_per_set=round(vps_hi, 6),
                fee_per_set=round(fps_hi, 6),
                net_edge=round(edge_hi, 6),
                apy_pct=round(apy_hi, 2),
                days_to_expiry=days_to_expiry,
                total_cost_usd=round(tot_hi, 4),
                total_fee_usd=round(fps_hi * q_hi, 4),
                min_depth_usd=round(min_elig_usd, 2),
                min_depth_ratio=round(ratio_hi, 2),
                legs=walks_hi,
            )

    # Binary search largest Q in [q_min, q_hi] that satisfies VWAP edge + budget + 1.5x depth
    lo = q_min
    hi = q_hi
    best_result: BundleQuote | None = None
    last_cps = cps_hi if ok_hi else top_cost_per_set
    last_vps = vps_hi if ok_hi else top_vwap_per_set
    last_fps = fps_hi if ok_hi else top_fee_per_set

    for _ in range(14):
        mid = 0.5 * (lo + hi)
        ok_m, cps_m, vps_m, fps_m, tot_m, ratio_m, walks_m = _walk_at(mid)
        if not ok_m:
            hi = mid
            continue
        last_cps, last_vps, last_fps = cps_m, vps_m, fps_m
        edge_ok, edge_m, apy_m = passes_edge_threshold(
            cps_m,
            days_to_expiry,
            max_cost_per_set_short=max_cost_per_set_short,
            short_horizon_days=short_horizon_days,
            min_edge_long=min_edge_long,
            min_apy_long_pct=min_apy_long_pct,
        )
        if edge_ok and tot_m <= budget_cap_usd + 1e-4:
            if tot_m >= min_bundle_usd - 1e-4:
                best_result = BundleQuote(
                    ok=True,
                    skip_reason="",
                    detail="ok",
                    shares=round(mid, 6),
                    cost_per_set=round(cps_m, 6),
                    vwap_per_set=round(vps_m, 6),
                    fee_per_set=round(fps_m, 6),
                    net_edge=round(edge_m, 6),
                    apy_pct=round(apy_m, 2),
                    days_to_expiry=days_to_expiry,
                    total_cost_usd=round(tot_m, 4),
                    total_fee_usd=round(fps_m * mid, 4),
                    min_depth_usd=round(min_elig_usd, 2),
                    min_depth_ratio=round(ratio_m, 2),
                    legs=walks_m,
                )
            lo = mid
        else:
            hi = mid

    if best_result is not None:
        return best_result

    # Also test exact q_min boundary once
    ok_lo, cps_lo, vps_lo, fps_lo, tot_lo, ratio_lo, walks_lo = _walk_at(q_min)
    if ok_lo and tot_lo >= min_bundle_usd - 1e-4 and tot_lo <= budget_cap_usd + 1e-4:
        edge_ok, edge_lo, apy_lo = passes_edge_threshold(
            cps_lo,
            days_to_expiry,
            max_cost_per_set_short=max_cost_per_set_short,
            short_horizon_days=short_horizon_days,
            min_edge_long=min_edge_long,
            min_apy_long_pct=min_apy_long_pct,
        )
        if edge_ok:
            return BundleQuote(
                ok=True,
                skip_reason="",
                detail="ok",
                shares=round(q_min, 6),
                cost_per_set=round(cps_lo, 6),
                vwap_per_set=round(vps_lo, 6),
                fee_per_set=round(fps_lo, 6),
                net_edge=round(edge_lo, 6),
                apy_pct=round(apy_lo, 2),
                days_to_expiry=days_to_expiry,
                total_cost_usd=round(tot_lo, 4),
                total_fee_usd=round(fps_lo * q_min, 4),
                min_depth_usd=round(min_elig_usd, 2),
                min_depth_ratio=round(ratio_lo, 2),
                legs=walks_lo,
            )
        last_cps, last_vps, last_fps = cps_lo, vps_lo, fps_lo

    edge_fail = 1.0 - last_cps
    apy_fail = calc_apy_pct(last_cps, days_to_expiry)
    return BundleQuote(
        ok=False,
        skip_reason="SKIP_EDGE",
        detail=(
            f"vwap_slippage_eroded_edge:cost={last_cps:.4f};edge={edge_fail * 100:.2f}%;"
            f"apy={apy_fail:.1f}%;days={days_to_expiry:.1f}"
        ),
        shares=0.0,
        cost_per_set=round(last_cps, 6),
        vwap_per_set=round(last_vps, 6),
        fee_per_set=round(last_fps, 6),
        net_edge=round(edge_fail, 6),
        apy_pct=round(apy_fail, 2),
        days_to_expiry=days_to_expiry,
        total_cost_usd=0.0,
        total_fee_usd=0.0,
        min_depth_usd=round(min_elig_usd, 2),
        min_depth_ratio=0.0,
        legs=[],
    )
