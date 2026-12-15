from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Any


@dataclass(slots=True)
class OrderLevel:
    price: float
    size: float  # outcome token shares


@dataclass(slots=True)
class BuySimulationResult:
    ok: bool
    reason: str
    vwap_price: float | None
    best_ask: float | None
    shares: float
    gross_usd: float
    net_usd: float
    fee_usd: float
    slippage_pct: float | None
    max_allowed_price: float
    available_usd: float
    levels_used: int
    worst_ask: float | None = None


@dataclass(slots=True)
class SellSimulationResult:
    ok: bool
    reason: str
    vwap_price: float | None
    best_bid: float | None
    shares_sold: float
    gross_usd: float
    net_usd: float
    fee_usd: float
    slippage_pct: float | None
    available_shares: float
    levels_used: int
    worst_bid: float | None = None


def parse_levels(raw_levels: Iterable[Mapping[str, Any]], ascending: bool) -> list[OrderLevel]:
    """Parse CLOB orderbook levels and sort explicitly.

    Note: Polymarket CLOB /book returns asks sorted descending (0.99 -> best_ask)
    and bids sorted ascending (0.01 -> best_bid), so explicit sorting is critical.
    """
    levels: list[OrderLevel] = []
    for item in raw_levels or []:
        try:
            price = float(item["price"])
            size = float(item["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if price > 0.0 and size > 0.0:
            levels.append(OrderLevel(price=price, size=size))
    levels.sort(key=lambda lvl: lvl.price, reverse=not ascending)
    return levels


def get_best_bid(book: Mapping[str, Any]) -> float | None:
    bids = parse_levels(book.get("bids", []), ascending=False)
    return bids[0].price if bids else None


def get_best_ask(book: Mapping[str, Any]) -> float | None:
    asks = parse_levels(book.get("asks", []), ascending=True)
    return asks[0].price if asks else None


def calc_max_buy_price(
    wallet_price: float,
    max_slippage_pct: float,
    max_slippage_abs: float,
) -> float:
    """Return the stricter (lower) of +max_slippage_pct% or +max_slippage_abs."""
    rel_limit = wallet_price * (1.0 + max_slippage_pct / 100.0)
    abs_limit = wallet_price + max_slippage_abs
    return min(rel_limit, abs_limit)


def simulate_buy_from_book(
    book: Mapping[str, Any],
    order_usd: float,
    wallet_price: float,
    fee_rate: float,
    max_slippage_pct: float,
    max_slippage_abs: float,
) -> BuySimulationResult:
    """Walk CLOB asks from lowest (best) price upwards to compute realistic VWAP.

    Fee model: `order_usd` (e.g. $60) is debited from cash; `fee_usd = order_usd * fee_rate`
    is deducted from the entry budget, and `net_usd = order_usd - fee_usd` buys shares
    at the live orderbook VWAP. Liquidity is verified against the full `order_usd` depth.
    """
    asks = parse_levels(book.get("asks", []), ascending=True)
    max_allowed = calc_max_buy_price(wallet_price, max_slippage_pct, max_slippage_abs)

    if not asks:
        return BuySimulationResult(
            ok=False,
            reason="empty_asks",
            vwap_price=None,
            best_ask=None,
            shares=0.0,
            gross_usd=order_usd,
            net_usd=0.0,
            fee_usd=0.0,
            slippage_pct=None,
            max_allowed_price=max_allowed,
            available_usd=0.0,
            levels_used=0,
        )

    best_ask = asks[0].price
    total_available_usd = sum(lvl.price * lvl.size for lvl in asks)

    # First check full order_usd depth and VWAP on full order_usd
    remaining_check = order_usd
    check_shares = 0.0
    levels_used = 0
    for lvl in asks:
        if remaining_check <= 1e-9:
            break
        lvl_usd = lvl.price * lvl.size
        take_usd = min(remaining_check, lvl_usd)
        check_shares += take_usd / lvl.price
        remaining_check -= take_usd
        levels_used += 1

    if remaining_check > 1e-6 or check_shares <= 0.0:
        partial_vwap = ((order_usd - remaining_check) / check_shares) if check_shares > 0 else None
        partial_slip = (
            ((partial_vwap - wallet_price) / wallet_price) * 100.0
            if partial_vwap is not None and wallet_price > 0
            else None
        )
        return BuySimulationResult(
            ok=False,
            reason=f"insufficient_liquidity (available=${total_available_usd:.2f} < ${order_usd:.2f})",
            vwap_price=partial_vwap,
            best_ask=best_ask,
            shares=0.0,
            gross_usd=order_usd,
            net_usd=0.0,
            fee_usd=0.0,
            slippage_pct=partial_slip,
            max_allowed_price=max_allowed,
            available_usd=total_available_usd,
            levels_used=levels_used,
        )

    fee_usd = order_usd * fee_rate
    net_usd = order_usd - fee_usd

    # Walk asks for exact shares obtained with net_usd
    remaining_net = net_usd
    bought_shares = 0.0
    net_levels_used = 0
    worst_ask = best_ask
    for lvl in asks:
        if remaining_net <= 1e-9:
            break
        lvl_usd = lvl.price * lvl.size
        take_usd = min(remaining_net, lvl_usd)
        bought_shares += take_usd / lvl.price
        remaining_net -= take_usd
        net_levels_used += 1
        worst_ask = lvl.price

    vwap_price = net_usd / bought_shares
    slippage_pct = ((vwap_price - wallet_price) / wallet_price) * 100.0 if wallet_price > 0 else 0.0

    # Enforce strict slippage check (using the more conservative of full-order VWAP and net VWAP)
    full_vwap = order_usd / check_shares
    effective_check_vwap = max(vwap_price, full_vwap)
    if effective_check_vwap > max_allowed + 1e-12:
        effective_slip = ((effective_check_vwap - wallet_price) / wallet_price) * 100.0
        return BuySimulationResult(
            ok=False,
            reason=(
                f"slippage_exceeded (vwap=${effective_check_vwap:.4f} > "
                f"max=${max_allowed:.4f}, slip={effective_slip:+.2f}%)"
            ),
            vwap_price=effective_check_vwap,
            best_ask=best_ask,
            shares=0.0,
            gross_usd=order_usd,
            net_usd=net_usd,
            fee_usd=fee_usd,
            slippage_pct=effective_slip,
            max_allowed_price=max_allowed,
            available_usd=total_available_usd,
            levels_used=levels_used,
        )

    return BuySimulationResult(
        ok=True,
        reason="ok",
        vwap_price=vwap_price,
        best_ask=best_ask,
        shares=bought_shares,
        gross_usd=order_usd,
        net_usd=net_usd,
        fee_usd=fee_usd,
        slippage_pct=slippage_pct,
        max_allowed_price=max_allowed,
        available_usd=total_available_usd,
        levels_used=net_levels_used,
        worst_ask=worst_ask,
    )


def simulate_sell_from_book(
    book: Mapping[str, Any],
    shares_to_sell: float,
    wallet_price: float,
    fee_rate: float,
) -> SellSimulationResult:
    """Walk CLOB bids from highest (best) price downwards to compute realistic sell VWAP."""
    bids = parse_levels(book.get("bids", []), ascending=False)
    if not bids or shares_to_sell <= 0.0:
        return SellSimulationResult(
            ok=False,
            reason="empty_bids" if not bids else "zero_shares",
            vwap_price=None,
            best_bid=None,
            shares_sold=0.0,
            gross_usd=0.0,
            net_usd=0.0,
            fee_usd=0.0,
            slippage_pct=None,
            available_shares=0.0,
            levels_used=0,
        )

    best_bid = bids[0].price
    available_shares = sum(lvl.size for lvl in bids)

    remaining = shares_to_sell
    sold_shares = 0.0
    gross_usd = 0.0
    levels_used = 0
    worst_bid = best_bid
    for lvl in bids:
        if remaining <= 1e-9:
            break
        take = min(remaining, lvl.size)
        gross_usd += take * lvl.price
        sold_shares += take
        remaining -= take
        levels_used += 1
        worst_bid = lvl.price

    if sold_shares <= 1e-9:
        return SellSimulationResult(
            ok=False,
            reason="no_bid_liquidity",
            vwap_price=None,
            best_bid=best_bid,
            shares_sold=0.0,
            gross_usd=0.0,
            net_usd=0.0,
            fee_usd=0.0,
            slippage_pct=None,
            available_shares=available_shares,
            levels_used=0,
        )

    vwap_price = gross_usd / sold_shares
    fee_usd = gross_usd * fee_rate
    net_usd = gross_usd - fee_usd
    # Positive slippage_pct on SELL means we received a lower price than the whale
    slippage_pct = ((wallet_price - vwap_price) / wallet_price) * 100.0 if wallet_price > 0 else 0.0
    partial_note = "ok" if remaining <= 1e-6 else f"partial_fill ({sold_shares:.2f}/{shares_to_sell:.2f})"

    return SellSimulationResult(
        ok=True,
        reason=partial_note,
        vwap_price=vwap_price,
        best_bid=best_bid,
        shares_sold=sold_shares,
        gross_usd=gross_usd,
        net_usd=net_usd,
        fee_usd=fee_usd,
        slippage_pct=slippage_pct,
        available_shares=available_shares,
        levels_used=levels_used,
        worst_bid=worst_bid,
    )
