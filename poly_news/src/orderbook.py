from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(slots=True)
class OrderLevel:
    price: float
    size: float  # number of outcome shares


@dataclass(slots=True)
class BookDepthInfo:
    best_bid: float | None
    best_ask: float | None
    spread: float | None
    mid_price: float | None
    depth_within_cap_usd: float
    total_ask_usd: float
    total_bid_usd: float


@dataclass(slots=True)
class BuyWalkResult:
    ok: bool
    reason: str
    vwap: float | None
    effective_price: float | None
    best_ask: float | None
    size_usd: float  # total USD cost (trade notional + fee)
    trade_usd: float  # notional paid into the orderbook
    fee_usd: float
    shares: float
    available_usd: float
    levels_used: int


@dataclass(slots=True)
class SellWalkResult:
    ok: bool
    reason: str
    best_bid: float | None
    sell_vwap: float | None
    shares_sold: float
    gross_proceeds_usd: float
    fee_usd: float
    net_proceeds_usd: float
    available_shares: float
    levels_used: int


def parse_levels(raw_levels: Iterable[Mapping[str, Any]] | None, ascending: bool) -> list[OrderLevel]:
    """Parse CLOB orderbook levels and explicitly sort them.

    Polymarket CLOB /book returns asks in descending price order (e.g. 0.99 -> best ask)
    and bids in ascending price order (e.g. 0.01 -> best bid). Explicit sorting is mandatory.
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


def get_best_ask(book: Mapping[str, Any] | None) -> float | None:
    if not book:
        return None
    asks = parse_levels(book.get("asks"), ascending=True)
    return asks[0].price if asks else None


def get_best_bid(book: Mapping[str, Any] | None) -> float | None:
    if not book:
        return None
    bids = parse_levels(book.get("bids"), ascending=False)
    return bids[0].price if bids else None


def get_mid_price(book: Mapping[str, Any] | None, fallback_price: float) -> float:
    """Reference mid-market valuation `(best_bid + best_ask) / 2`."""
    best_bid = get_best_bid(book)
    best_ask = get_best_ask(book)
    if best_bid is not None and best_ask is not None:
        return 0.5 * (best_bid + best_ask)
    if best_bid is not None:
        return best_bid
    if best_ask is not None and best_ask <= 0.05:
        return 0.0
    return fallback_price


def inspect_book_depth(
    book: Mapping[str, Any] | None,
    max_ask_slippage_abs: float = 0.03,
) -> BookDepthInfo:
    """Compute sorted best bid/ask, spread, mid, and ask liquidity within `best_ask + max_ask_slippage_abs`."""
    if not book:
        return BookDepthInfo(
            best_bid=None,
            best_ask=None,
            spread=None,
            mid_price=None,
            depth_within_cap_usd=0.0,
            total_ask_usd=0.0,
            total_bid_usd=0.0,
        )

    bids = parse_levels(book.get("bids"), ascending=False)
    asks = parse_levels(book.get("asks"), ascending=True)

    best_bid = bids[0].price if bids else None
    best_ask = asks[0].price if asks else None
    spread = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None
    mid = (0.5 * (best_bid + best_ask)) if (best_bid is not None and best_ask is not None) else None
    total_ask_usd = sum(lvl.price * lvl.size for lvl in asks)
    total_bid_usd = sum(lvl.price * lvl.size for lvl in bids)

    depth_cap_usd = 0.0
    if best_ask is not None:
        price_cap = best_ask + max_ask_slippage_abs + 1e-9
        depth_cap_usd = sum(lvl.price * lvl.size for lvl in asks if lvl.price <= price_cap)

    return BookDepthInfo(
        best_bid=best_bid,
        best_ask=best_ask,
        spread=spread,
        mid_price=mid,
        depth_within_cap_usd=depth_cap_usd,
        total_ask_usd=total_ask_usd,
        total_bid_usd=total_bid_usd,
    )


def simulate_buy_vwap(
    book: Mapping[str, Any] | None,
    size_usd: float,
    fee_rate: float = 0.0125,
    max_ask_slippage_abs: float | None = 0.03,
) -> BuyWalkResult:
    """Walk sorted asks ascending (optionally capped at `best_ask + max_ask_slippage_abs`).

    Accounting model:
      - Total cash spent = `size_usd`
      - Orderbook notional = `trade_usd = size_usd / (1 + fee_rate)`
      - Taker fee = `fee_usd = size_usd - trade_usd`
      - `vwap = trade_usd / shares`
      - `effective_price = vwap * (1 + fee_rate) == size_usd / shares`
    """
    if not book or size_usd <= 0.0:
        return BuyWalkResult(
            ok=False,
            reason="empty_book_or_invalid_size",
            vwap=None,
            effective_price=None,
            best_ask=None,
            size_usd=size_usd,
            trade_usd=0.0,
            fee_usd=0.0,
            shares=0.0,
            available_usd=0.0,
            levels_used=0,
        )

    asks = parse_levels(book.get("asks"), ascending=True)
    if not asks:
        return BuyWalkResult(
            ok=False,
            reason="empty_asks",
            vwap=None,
            effective_price=None,
            best_ask=None,
            size_usd=size_usd,
            trade_usd=0.0,
            fee_usd=0.0,
            shares=0.0,
            available_usd=0.0,
            levels_used=0,
        )

    best_ask = asks[0].price
    if max_ask_slippage_abs is not None:
        price_cap = best_ask + max_ask_slippage_abs + 1e-9
        eligible_asks = [lvl for lvl in asks if lvl.price <= price_cap]
    else:
        eligible_asks = asks

    available_usd = sum(lvl.price * lvl.size for lvl in eligible_asks)
    trade_usd = size_usd / (1.0 + fee_rate)
    fee_usd = size_usd - trade_usd

    if available_usd + 1e-9 < trade_usd:
        return BuyWalkResult(
            ok=False,
            reason="insufficient_ask_depth",
            vwap=None,
            effective_price=None,
            best_ask=best_ask,
            size_usd=size_usd,
            trade_usd=trade_usd,
            fee_usd=fee_usd,
            shares=0.0,
            available_usd=available_usd,
            levels_used=0,
        )

    remaining_usd = trade_usd
    total_shares = 0.0
    levels_used = 0
    for lvl in eligible_asks:
        if remaining_usd <= 1e-12:
            break
        lvl_usd = lvl.price * lvl.size
        take_usd = min(remaining_usd, lvl_usd)
        total_shares += take_usd / lvl.price
        remaining_usd -= take_usd
        levels_used += 1

    if total_shares <= 0.0 or remaining_usd > 1e-6:
        return BuyWalkResult(
            ok=False,
            reason="partial_fill_failed",
            vwap=None,
            effective_price=None,
            best_ask=best_ask,
            size_usd=size_usd,
            trade_usd=trade_usd,
            fee_usd=fee_usd,
            shares=0.0,
            available_usd=available_usd,
            levels_used=levels_used,
        )

    vwap = trade_usd / total_shares
    effective_price = vwap * (1.0 + fee_rate)
    return BuyWalkResult(
        ok=True,
        reason="ok",
        vwap=vwap,
        effective_price=effective_price,
        best_ask=best_ask,
        size_usd=size_usd,
        trade_usd=trade_usd,
        fee_usd=fee_usd,
        shares=total_shares,
        available_usd=available_usd,
        levels_used=levels_used,
    )


def simulate_sell_bids_vwap(
    book: Mapping[str, Any] | None,
    shares_to_sell: float,
    fee_rate: float = 0.0125,
) -> SellWalkResult:
    """Walk sorted bids descending (highest bid first) to simulate full Take-Profit exit."""
    if not book or shares_to_sell <= 0.0:
        return SellWalkResult(
            ok=False,
            reason="empty_book_or_invalid_shares",
            best_bid=None,
            sell_vwap=None,
            shares_sold=0.0,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            available_shares=0.0,
            levels_used=0,
        )

    bids = parse_levels(book.get("bids"), ascending=False)
    if not bids:
        return SellWalkResult(
            ok=False,
            reason="empty_bids",
            best_bid=None,
            sell_vwap=None,
            shares_sold=0.0,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            available_shares=0.0,
            levels_used=0,
        )

    best_bid = bids[0].price
    available_shares = sum(lvl.size for lvl in bids)
    if available_shares + 1e-9 < shares_to_sell:
        return SellWalkResult(
            ok=False,
            reason="insufficient_bid_depth",
            best_bid=best_bid,
            sell_vwap=None,
            shares_sold=0.0,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            available_shares=available_shares,
            levels_used=0,
        )

    remaining_shares = shares_to_sell
    gross_usd = 0.0
    levels_used = 0
    for lvl in bids:
        if remaining_shares <= 1e-12:
            break
        take_shares = min(remaining_shares, lvl.size)
        gross_usd += take_shares * lvl.price
        remaining_shares -= take_shares
        levels_used += 1

    if remaining_shares > 1e-6 or gross_usd <= 0.0:
        return SellWalkResult(
            ok=False,
            reason="partial_bid_fill_failed",
            best_bid=best_bid,
            sell_vwap=None,
            shares_sold=0.0,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            available_shares=available_shares,
            levels_used=levels_used,
        )

    sell_vwap = gross_usd / shares_to_sell
    fee_usd = gross_usd * fee_rate
    net_proceeds_usd = gross_usd - fee_usd
    return SellWalkResult(
        ok=True,
        reason="ok",
        best_bid=best_bid,
        sell_vwap=sell_vwap,
        shares_sold=shares_to_sell,
        gross_proceeds_usd=gross_usd,
        fee_usd=fee_usd,
        net_proceeds_usd=net_proceeds_usd,
        available_shares=available_shares,
        levels_used=levels_used,
    )
