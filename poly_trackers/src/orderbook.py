"""Multi-level CLOB VWAP orderbook math, real Gamma feeSchedule taker fees & fractional Kelly sizing."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(slots=True)
class OrderLevel:
    price: float
    size: float


@dataclass(slots=True)
class TrackerBuyQuote:
    ok: bool
    reject_reason: str | None = None
    shares: float = 0.0
    gross_usd: float = 0.0
    fee_usd: float = 0.0
    total_cost_usd: float = 0.0
    entry_vwap: float = 0.0
    effective_cost_per_share: float = 0.0
    net_edge: float = 0.0
    net_roi: float = 0.0
    best_ask: float = 0.0
    best_bid: float = 0.0
    depth_shares_within_cap: float = 0.0
    depth_usd_within_cap: float = 0.0
    levels_consumed: int = 0


@dataclass(slots=True)
class TrackerSellQuote:
    ok: bool
    shares: float = 0.0
    gross_usd: float = 0.0
    fee_usd: float = 0.0
    net_payout_usd: float = 0.0
    exit_vwap: float = 0.0
    net_bid_per_share: float = 0.0
    best_bid: float = 0.0
    levels_consumed: int = 0
    reason: str | None = None


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        x = float(val)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def extract_fee_schedule(
    market: Mapping[str, Any],
    *,
    default_rate: float = 0.01,
    default_exponent: float = 1.0,
) -> tuple[float, float]:
    """Extract real Gamma `feeSchedule` `(rate, exponent)`. `feesEnabled=False` -> `(0.0, 1.0)`."""
    fees_enabled = market.get("feesEnabled")
    if fees_enabled is False or str(fees_enabled).strip().lower() == "false":
        return 0.0, 1.0

    sched = market.get("feeSchedule")
    if isinstance(sched, str):
        try:
            sched = json.loads(sched)
        except json.JSONDecodeError:
            sched = None
    if isinstance(sched, Mapping):
        rate = _safe_float(sched.get("rate"), -1.0)
        exp = _safe_float(sched.get("exponent"), 1.0)
        if rate >= 0.0:
            return max(0.0, min(0.25, rate)), max(0.5, min(4.0, exp))

    taker_bps = market.get("takerBaseFee")
    if taker_bps is not None:
        bps = _safe_float(taker_bps, -1.0)
        if bps >= 0.0:
            return max(0.0, min(0.25, bps / 10000.0)), 1.0

    return max(0.0, default_rate), max(0.5, default_exponent)


def compute_taker_fee_usd(
    shares: float,
    price: float,
    *,
    fee_rate: float,
    fee_exponent: float = 1.0,
) -> float:
    """Polymarket CLOB taker fee in USDC for `shares` at `price` (`rate * (p*(1-p))^exp`)."""
    if shares <= 0.0 or fee_rate <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0.0
    p = max(1e-6, min(1.0 - 1e-6, price))
    return shares * fee_rate * ((p * (1.0 - p)) ** fee_exponent)


def parse_orderbook_side(raw_levels: Any, *, side: str) -> list[OrderLevel]:
    levels: list[OrderLevel] = []
    if not isinstance(raw_levels, Sequence) or isinstance(raw_levels, (str, bytes)):
        return levels
    for lvl in raw_levels:
        if isinstance(lvl, Mapping):
            px = _safe_float(lvl.get("price"), -1.0)
            sz = _safe_float(lvl.get("size"), 0.0)
        elif isinstance(lvl, Sequence) and len(lvl) >= 2:
            px = _safe_float(lvl[0], -1.0)
            sz = _safe_float(lvl[1], 0.0)
        else:
            continue
        if 0.0001 <= px <= 0.9999 and sz > 1e-9:
            levels.append(OrderLevel(price=px, size=sz))
    levels.sort(key=lambda x: x.price, reverse=(side == "bids"))
    return levels


def compute_kelly_stake_usd(
    *,
    model_prob: float,
    effective_cost_per_share: float,
    equity_usd: float,
    kelly_fraction: float = 0.15,
    min_position_usd: float = 15.0,
    max_position_equity_pct: float = 0.03,
    hard_cap_usd: float | None = None,
) -> float:
    """Compute fractional Kelly stake for a binary contract paying $1.00 on win.

    Full Kelly fraction for binary contract costing `c` with win prob `p`:
        f* = (p - c) / (1 - c)
    Stake = clamp(equity * kelly_fraction * f*, min_position_usd, max_position_equity_pct * equity).
    """
    c = effective_cost_per_share
    p = model_prob
    if equity_usd <= 0.0 or c <= 0.0 or c >= 0.9999 or p <= c:
        return 0.0
    full_kelly = (p - c) / max(1e-6, 1.0 - c)
    raw_usd = equity_usd * max(0.01, kelly_fraction) * max(0.0, full_kelly)
    max_single = equity_usd * max_position_equity_pct
    if hard_cap_usd is not None:
        max_single = min(max_single, hard_cap_usd)
    if max_single < min_position_usd - 1e-9:
        return 0.0
    # Clamp strictly into [min_position_usd, max_single]
    return round(max(min_position_usd, min(raw_usd, max_single)), 2)


def simulate_buy_tracker(
    book: Mapping[str, Any] | None,
    *,
    model_prob: float,
    target_budget_usd: float,
    min_position_usd: float = 15.0,
    min_price: float = 0.15,
    max_price: float = 0.90,
    min_edge: float = 0.06,
    is_dead_deterministic_no: bool = False,
    dead_no_min_net_roi: float = 0.008,
    depth_buffer_multiplier: float = 1.5,
    fee_rate: float = 0.01,
    fee_exponent: float = 1.0,
) -> TrackerBuyQuote:
    """Evaluate buying YES or NO on a count bucket via multi-level CLOB VWAP + Gamma taker fee."""
    if not isinstance(book, Mapping):
        return TrackerBuyQuote(ok=False, reject_reason="SKIP_LIQUIDITY")

    asks = parse_orderbook_side(book.get("asks"), side="asks")
    bids = parse_orderbook_side(book.get("bids"), side="bids")
    if not asks:
        return TrackerBuyQuote(ok=False, reject_reason="SKIP_LIQUIDITY")

    best_ask = asks[0].price
    best_bid = bids[0].price if bids else 0.0

    # Price bounds check
    if best_ask < min_price - 1e-9 or best_ask > max_price + 1e-9:
        return TrackerBuyQuote(
            ok=False,
            reject_reason="SKIP_PRICE_WINDOW",
            best_ask=best_ask,
            best_bid=best_bid,
        )

    # Compute ask depth within the max_price ceiling (and not exceeding model_prob - min_edge for prob trades)
    if is_dead_deterministic_no:
        price_ceiling = max_price
    else:
        price_ceiling = min(max_price, max(best_ask, model_prob - min_edge + 0.01))

    depth_shares_cap = 0.0
    depth_usd_cap = 0.0
    for lvl in asks:
        if lvl.price > price_ceiling + 1e-9:
            break
        depth_shares_cap += lvl.size
        depth_usd_cap += lvl.size * lvl.price

    max_buffered_usd = depth_usd_cap / max(1.0, depth_buffer_multiplier)
    if max_buffered_usd < min_position_usd - 1e-9:
        return TrackerBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    effective_budget = min(target_budget_usd, max_buffered_usd)
    if effective_budget < min_position_usd - 1e-9:
        return TrackerBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    remaining_budget = effective_budget
    filled_shares = 0.0
    gross_usd = 0.0
    fee_usd = 0.0
    levels_used = 0

    for lvl in asks:
        if remaining_budget <= 1e-6 or lvl.price > price_ceiling + 1e-9:
            break
        fee_per_share = compute_taker_fee_usd(1.0, lvl.price, fee_rate=fee_rate, fee_exponent=fee_exponent)
        unit_total = lvl.price + fee_per_share
        if unit_total <= 0.0:
            continue
        take = min(lvl.size, remaining_budget / unit_total)
        if take <= 1e-9:
            break
        lg = take * lvl.price
        lf = take * fee_per_share
        filled_shares += take
        gross_usd += lg
        fee_usd += lf
        remaining_budget -= (lg + lf)
        levels_used += 1

    total_cost = gross_usd + fee_usd
    if filled_shares <= 1e-9 or total_cost < min_position_usd - 1e-6:
        return TrackerBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    if depth_shares_cap + 1e-9 < filled_shares * depth_buffer_multiplier:
        return TrackerBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    entry_vwap = gross_usd / filled_shares
    eff_cost = total_cost / filled_shares
    net_edge = model_prob - eff_cost
    net_roi = (1.0 - eff_cost) / eff_cost if eff_cost > 0.0 else -1.0

    if entry_vwap < min_price - 1e-9 or entry_vwap > max_price + 1e-9:
        return TrackerBuyQuote(
            ok=False,
            reject_reason="SKIP_PRICE_WINDOW",
            shares=round(filled_shares, 6),
            gross_usd=round(gross_usd, 4),
            fee_usd=round(fee_usd, 4),
            total_cost_usd=round(total_cost, 4),
            entry_vwap=round(entry_vwap, 6),
            effective_cost_per_share=round(eff_cost, 6),
            net_edge=round(net_edge, 6),
            net_roi=round(net_roi, 6),
            best_ask=best_ask,
            best_bid=best_bid,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
            levels_consumed=levels_used,
        )

    if is_dead_deterministic_no:
        if net_roi < dead_no_min_net_roi - 1e-9:
            return TrackerBuyQuote(
                ok=False,
                reject_reason="SKIP_EDGE",
                shares=round(filled_shares, 6),
                gross_usd=round(gross_usd, 4),
                fee_usd=round(fee_usd, 4),
                total_cost_usd=round(total_cost, 4),
                entry_vwap=round(entry_vwap, 6),
                effective_cost_per_share=round(eff_cost, 6),
                net_edge=round(net_edge, 6),
                net_roi=round(net_roi, 6),
                best_ask=best_ask,
                best_bid=best_bid,
                depth_shares_within_cap=round(depth_shares_cap, 4),
                depth_usd_within_cap=round(depth_usd_cap, 2),
                levels_consumed=levels_used,
            )
    else:
        if net_edge < min_edge - 1e-9:
            return TrackerBuyQuote(
                ok=False,
                reject_reason="SKIP_EDGE",
                shares=round(filled_shares, 6),
                gross_usd=round(gross_usd, 4),
                fee_usd=round(fee_usd, 4),
                total_cost_usd=round(total_cost, 4),
                entry_vwap=round(entry_vwap, 6),
                effective_cost_per_share=round(eff_cost, 6),
                net_edge=round(net_edge, 6),
                net_roi=round(net_roi, 6),
                best_ask=best_ask,
                best_bid=best_bid,
                depth_shares_within_cap=round(depth_shares_cap, 4),
                depth_usd_within_cap=round(depth_usd_cap, 2),
                levels_consumed=levels_used,
            )

    return TrackerBuyQuote(
        ok=True,
        reject_reason=None,
        shares=round(filled_shares, 6),
        gross_usd=round(gross_usd, 4),
        fee_usd=round(fee_usd, 4),
        total_cost_usd=round(total_cost, 4),
        entry_vwap=round(entry_vwap, 6),
        effective_cost_per_share=round(eff_cost, 6),
        net_edge=round(net_edge, 6),
        net_roi=round(net_roi, 6),
        best_ask=best_ask,
        best_bid=best_bid,
        depth_shares_within_cap=round(depth_shares_cap, 4),
        depth_usd_within_cap=round(depth_usd_cap, 2),
        levels_consumed=levels_used,
    )


def simulate_sell_shares(
    book: Mapping[str, Any] | None,
    shares: float,
    *,
    fee_rate: float = 0.01,
    fee_exponent: float = 1.0,
) -> TrackerSellQuote:
    """Walk CLOB bids descending to simulate early take-profit (`TRACKER_TP`)."""
    if shares <= 0.0:
        return TrackerSellQuote(ok=False, reason="non_positive_shares")
    if not isinstance(book, Mapping):
        return TrackerSellQuote(ok=False, reason="empty_book")
    bids = parse_orderbook_side(book.get("bids"), side="bids")
    if not bids:
        return TrackerSellQuote(ok=False, reason="no_bids")

    best_bid = bids[0].price
    remaining = shares
    gross = 0.0
    fee = 0.0
    levels_used = 0
    for lvl in bids:
        if remaining <= 1e-9:
            break
        take = min(remaining, lvl.size)
        gross += take * lvl.price
        fee += compute_taker_fee_usd(take, lvl.price, fee_rate=fee_rate, fee_exponent=fee_exponent)
        remaining -= take
        levels_used += 1

    if remaining > 1e-6:
        return TrackerSellQuote(ok=False, best_bid=best_bid, reason="insufficient_bid_depth")

    net = max(0.0, gross - fee)
    return TrackerSellQuote(
        ok=True,
        shares=round(shares, 6),
        gross_usd=round(gross, 4),
        fee_usd=round(fee, 4),
        net_payout_usd=round(net, 4),
        exit_vwap=round(gross / shares, 6),
        net_bid_per_share=round(net / shares, 6),
        best_bid=best_bid,
        levels_consumed=levels_used,
    )
