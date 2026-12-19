"""CLOB multi-level VWAP orderbook math and real Gamma feeSchedule taker fees for sim_poly_bonds."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(slots=True)
class OrderLevel:
    price: float
    size: float  # shares available at this level


@dataclass(slots=True)
class BondBuyQuote:
    ok: bool
    reject_reason: str | None = None  # SKIP_PRICE_WINDOW | SKIP_NET_ROI | SKIP_LIQUIDITY | SKIP_SPREAD | SKIP_EMPTY_BOOK
    shares: float = 0.0
    gross_usd: float = 0.0
    fee_usd: float = 0.0
    total_cost_usd: float = 0.0
    entry_vwap: float = 0.0
    effective_cost_per_share: float = 0.0
    net_roi: float = 0.0
    best_ask: float = 0.0
    best_bid: float = 0.0
    spread: float = 0.0
    worst_fill_price: float = 0.0
    depth_shares_within_cap: float = 0.0
    depth_usd_within_cap: float = 0.0
    levels_consumed: int = 0


@dataclass(slots=True)
class BondSellQuote:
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
    """Extract real Polymarket Gamma `feeSchedule` `(rate, exponent)`.

    Rules:
    - If `feesEnabled` is explicitly False -> `(0.0, 1.0)` (zero-fee market).
    - If `feeSchedule` dict/JSON has `rate` -> `(rate, exponent)`.
    - Otherwise check `takerBaseFee` (bps) or fall back to `(default_rate, default_exponent)`.
    """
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


def taker_fee_per_dollar_stake(
    price: float,
    *,
    fee_rate: float,
    fee_exponent: float = 1.0,
) -> float:
    """Real Polymarket taker fee per $1 of stake at price `p`.

    Since `fee_usd = shares * rate * (p*(1-p))^exp` and `$1` stake buys `1/p` shares:
    - For `exp == 1`: `fee_per_dollar = (1/p) * rate * p * (1 - p) = rate * (1 - p)`.
    - For `p = 0.97, rate = 0.05, exp = 1`: `0.05 * 0.03 = 0.0015` (0.15%).
    - General: `rate * (p ** (exp - 1)) * ((1 - p) ** exp)`.
    """
    if fee_rate <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0.0
    p = max(1e-6, min(1.0 - 1e-6, price))
    return fee_rate * (p ** (fee_exponent - 1.0)) * ((1.0 - p) ** fee_exponent)


def compute_taker_fee_usd(
    shares: float,
    price: float,
    *,
    fee_rate: float,
    fee_exponent: float = 1.0,
) -> float:
    """Polymarket CLOB taker fee in USDC for `shares` filled at `price`."""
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


def extract_best_bid_ask(book: Mapping[str, Any] | None) -> tuple[float, float]:
    """Return `(best_bid, best_ask)` from raw CLOB orderbook dict (0.0 if missing)."""
    if not isinstance(book, Mapping):
        return 0.0, 0.0
    bids = parse_orderbook_side(book.get("bids"), side="bids")
    asks = parse_orderbook_side(book.get("asks"), side="asks")
    best_bid = bids[0].price if bids else 0.0
    best_ask = asks[0].price if asks else 0.0
    return best_bid, best_ask


def simulate_buy_bond(
    book: Mapping[str, Any] | None,
    *,
    target_budget_usd: float,
    min_position_usd: float = 15.0,
    min_price: float = 0.94,
    max_price: float = 0.992,
    min_net_roi: float = 0.008,
    max_spread: float = 0.03,
    depth_buffer_multiplier: float = 1.5,
    fee_rate: float = 0.01,
    fee_exponent: float = 1.0,
) -> BondBuyQuote:
    """Evaluate buying a post-factum settlement bond across multi-level CLOB asks.

    Enforces:
    1. Best ask within `[min_price, max_price]` (`[$0.940, $0.992]`).
    2. Spread `best_ask - best_bid <= max_spread` (`<= $0.03`, anti-dispute filter).
    3. Multi-level VWAP + real Gamma `feeSchedule` taker fee achieves `net_roi >= min_net_roi` (`>= 0.8%`).
    4. Orderbook depth within `max_price` covers filled size by `>= depth_buffer_multiplier` (`>= 1.5x`).
    5. Dynamically sizes down to `min(target_budget_usd, depth_usd / depth_buffer_multiplier)` if `>= min_position_usd`.
    """
    if not isinstance(book, Mapping):
        return BondBuyQuote(ok=False, reject_reason="SKIP_EMPTY_BOOK")

    asks = parse_orderbook_side(book.get("asks"), side="asks")
    bids = parse_orderbook_side(book.get("bids"), side="bids")
    if not asks:
        return BondBuyQuote(ok=False, reject_reason="SKIP_EMPTY_BOOK")

    best_ask = asks[0].price
    best_bid = bids[0].price if bids else 0.0
    spread = round(best_ask - best_bid, 6) if best_bid > 0.0 else 1.0

    # Price window check on best_ask first
    if best_ask < min_price or best_ask > max_price:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_PRICE_WINDOW",
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
        )

    # Spread anti-dispute check (if bids are missing or spread > $0.03)
    if best_bid <= 0.0 or spread > max_spread + 1e-9:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_DISPUTE_RISK",
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
        )

    # Compute available ask depth at prices <= max_price
    depth_shares_cap = 0.0
    depth_usd_cap = 0.0
    for lvl in asks:
        if lvl.price > max_price + 1e-9:
            break
        depth_shares_cap += lvl.size
        depth_usd_cap += lvl.size * lvl.price

    max_buffered_usd = depth_usd_cap / max(1.0, depth_buffer_multiplier)
    if max_buffered_usd < min_position_usd - 1e-9:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    effective_budget = min(target_budget_usd, max_buffered_usd)
    if effective_budget < min_position_usd - 1e-9:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    # Walk ask levels spending up to `effective_budget` (including fees) while keeping price <= max_price
    remaining_budget = effective_budget
    filled_shares = 0.0
    gross_usd = 0.0
    fee_usd = 0.0
    worst_px = 0.0
    levels_used = 0

    for lvl in asks:
        if remaining_budget <= 1e-6 or lvl.price > max_price + 1e-9:
            break
        fee_per_share = compute_taker_fee_usd(1.0, lvl.price, fee_rate=fee_rate, fee_exponent=fee_exponent)
        unit_total_cost = lvl.price + fee_per_share
        if unit_total_cost <= 0.0:
            continue
        max_shares_here = remaining_budget / unit_total_cost
        take = min(lvl.size, max_shares_here)
        if take <= 1e-9:
            break
        level_gross = take * lvl.price
        level_fee = take * fee_per_share
        filled_shares += take
        gross_usd += level_gross
        fee_usd += level_fee
        remaining_budget -= (level_gross + level_fee)
        worst_px = lvl.price
        levels_used += 1

    total_cost = gross_usd + fee_usd
    if filled_shares <= 1e-9 or total_cost < min_position_usd - 1e-6:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    # Verify depth buffer on shares directly (ask depth up to worst_px OR max_price >= 1.5x filled_shares)
    if depth_shares_cap + 1e-9 < filled_shares * depth_buffer_multiplier:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_LIQUIDITY",
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
        )

    entry_vwap = gross_usd / filled_shares
    eff_cost_per_share = total_cost / filled_shares
    net_roi = (1.0 - eff_cost_per_share) / eff_cost_per_share if eff_cost_per_share > 0.0 else -1.0

    # Verify VWAP within price window
    if entry_vwap < min_price - 1e-9 or entry_vwap > max_price + 1e-9:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_PRICE_WINDOW",
            shares=round(filled_shares, 6),
            gross_usd=round(gross_usd, 4),
            fee_usd=round(fee_usd, 4),
            total_cost_usd=round(total_cost, 4),
            entry_vwap=round(entry_vwap, 6),
            effective_cost_per_share=round(eff_cost_per_share, 6),
            net_roi=round(net_roi, 6),
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
            worst_fill_price=worst_px,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
            levels_consumed=levels_used,
        )

    # Verify Net ROI >= 0.8% after real taker fee
    if net_roi < min_net_roi - 1e-9:
        return BondBuyQuote(
            ok=False,
            reject_reason="SKIP_NET_ROI",
            shares=round(filled_shares, 6),
            gross_usd=round(gross_usd, 4),
            fee_usd=round(fee_usd, 4),
            total_cost_usd=round(total_cost, 4),
            entry_vwap=round(entry_vwap, 6),
            effective_cost_per_share=round(eff_cost_per_share, 6),
            net_roi=round(net_roi, 6),
            best_ask=best_ask,
            best_bid=best_bid,
            spread=spread,
            worst_fill_price=worst_px,
            depth_shares_within_cap=round(depth_shares_cap, 4),
            depth_usd_within_cap=round(depth_usd_cap, 2),
            levels_consumed=levels_used,
        )

    return BondBuyQuote(
        ok=True,
        reject_reason=None,
        shares=round(filled_shares, 6),
        gross_usd=round(gross_usd, 4),
        fee_usd=round(fee_usd, 4),
        total_cost_usd=round(total_cost, 4),
        entry_vwap=round(entry_vwap, 6),
        effective_cost_per_share=round(eff_cost_per_share, 6),
        net_roi=round(net_roi, 6),
        best_ask=best_ask,
        best_bid=best_bid,
        spread=spread,
        worst_fill_price=worst_px,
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
) -> BondSellQuote:
    """Walk CLOB bids descending to simulate exiting `shares` (for BOND_DISPUTE_STOP / BOND_EARLY_EXIT)."""
    if shares <= 0.0:
        return BondSellQuote(ok=False, reason="non_positive_shares")
    if not isinstance(book, Mapping):
        return BondSellQuote(ok=False, reason="empty_book")
    bids = parse_orderbook_side(book.get("bids"), side="bids")
    if not bids:
        return BondSellQuote(ok=False, reason="no_bids")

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
        # Partial fill fallback for emergency stops (caller can still inspect best_bid)
        filled = shares - remaining
        if filled <= 1e-9:
            return BondSellQuote(ok=False, best_bid=best_bid, reason="insufficient_bid_depth")
        net = max(0.0, gross - fee)
        return BondSellQuote(
            ok=False,
            shares=round(filled, 6),
            gross_usd=round(gross, 4),
            fee_usd=round(fee, 4),
            net_payout_usd=round(net, 4),
            exit_vwap=round(gross / filled, 6),
            net_bid_per_share=round(net / filled, 6),
            best_bid=best_bid,
            levels_consumed=levels_used,
            reason="insufficient_bid_depth",
        )

    net = max(0.0, gross - fee)
    return BondSellQuote(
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
