from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(slots=True)
class OrderLevel:
    price: float
    size: float


@dataclass(slots=True)
class BookDepthInfo:
    best_bid: float | None
    best_ask: float | None
    spread: float | None
    mid_price: float | None
    depth_within_cap_usd: float
    total_ask_usd: float


@dataclass(slots=True)
class BuyWalkResult:
    ok: bool
    reason: str
    vwap: float | None
    effective_price: float | None
    best_ask: float | None
    size_usd: float
    trade_usd: float
    fee_usd: float
    shares: float
    available_usd: float
    levels_used: int


@dataclass(slots=True)
class SellWalkResult:
    ok: bool
    reason: str
    vwap: float | None
    best_bid: float | None
    shares: float
    gross_usd: float
    fee_usd: float
    net_payout_usd: float
    available_shares: float
    levels_used: int


def parse_levels(raw_levels: Iterable[Mapping[str, Any]] | None, ascending: bool) -> list[OrderLevel]:
    """Parse CLOB orderbook levels and explicitly sort them."""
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
    if not book:
        return BookDepthInfo(
            best_bid=None,
            best_ask=None,
            spread=None,
            mid_price=None,
            depth_within_cap_usd=0.0,
            total_ask_usd=0.0,
        )

    bids = parse_levels(book.get("bids"), ascending=False)
    asks = parse_levels(book.get("asks"), ascending=True)

    best_bid = bids[0].price if bids else None
    best_ask = asks[0].price if asks else None
    spread = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None
    mid = (0.5 * (best_bid + best_ask)) if (best_bid is not None and best_ask is not None) else None
    total_ask_usd = sum(lvl.price * lvl.size for lvl in asks)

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
    )


def calc_crypto_fee_per_share(
    price: float,
    rate: float = 0.01,
    exponent: float = 1.0,
) -> float:
    """Polymarket CLOB V2 crypto taker fee per share: `rate * (p * (1 - p)) ** exponent`."""
    p = max(0.0, min(1.0, float(price)))
    return max(0.0, float(rate)) * (p * (1.0 - p)) ** max(0.0, float(exponent))


def calc_crypto_net_bid_price(
    bid_price: float,
    rate: float = 0.01,
    exponent: float = 1.0,
) -> float:
    """Per-share net proceeds after CLOB V2 crypto taker fee: `bid - rate * (bid*(1-bid))^exp`."""
    p = max(0.0, min(1.0, float(bid_price)))
    return max(0.0, p - calc_crypto_fee_per_share(p, rate=rate, exponent=exponent))


def simulate_buy_vwap(
    book: Mapping[str, Any] | None,
    size_usd: float,
    fee_rate: float = 0.0125,
    max_ask_slippage_abs: float | None = None,
    *,
    fee_schedule_rate: float | None = 0.01,
    fee_schedule_exponent: float = 1.0,
) -> BuyWalkResult:
    """Walk sorted asks from lowest price upwards.

    Accounting model (real Polymarket CLOB V2 when `fee_schedule_rate` is set, default 0.01):
      - Total cash spent = size_usd
      - At ask level p: fee per share = rate * (p * (1 - p)) ** exp
      - Cost per share = p + fee_per_share, so trade_usd + fee_usd == size_usd identically
      - vwap = trade_usd / shares
      - effective_price = size_usd / shares (on 1 level: p + rate * p * (1 - p))
    Legacy fallback when `fee_schedule_rate is None`: flat `fee_rate` (trade_usd = size_usd / (1 + fee_rate)).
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

    if fee_schedule_rate is not None:
        avail_cash_cap = sum(
            lvl.size * (lvl.price + calc_crypto_fee_per_share(lvl.price, fee_schedule_rate, fee_schedule_exponent))
            for lvl in eligible_asks
        )
        if avail_cash_cap + 1e-6 < size_usd:
            return BuyWalkResult(
                ok=False,
                reason=f"insufficient_liquidity (avail=${available_usd:.2f} < size=${size_usd:.2f})",
                vwap=None,
                effective_price=None,
                best_ask=best_ask,
                size_usd=size_usd,
                trade_usd=0.0,
                fee_usd=0.0,
                shares=0.0,
                available_usd=available_usd,
                levels_used=0,
            )

        remaining_cash = float(size_usd)
        shares = 0.0
        trade_usd = 0.0
        fee_usd = 0.0
        levels_used = 0
        for lvl in eligible_asks:
            if remaining_cash <= 1e-9:
                break
            fps = calc_crypto_fee_per_share(lvl.price, fee_schedule_rate, fee_schedule_exponent)
            cost_per_share = lvl.price + fps
            lvl_cash = lvl.size * cost_per_share
            take_cash = min(remaining_cash, lvl_cash)
            take_shares = take_cash / cost_per_share
            shares += take_shares
            trade_usd += take_shares * lvl.price
            fee_usd += take_shares * fps
            remaining_cash -= take_cash
            levels_used += 1

        if remaining_cash > 1e-6 or shares <= 0.0:
            return BuyWalkResult(
                ok=False,
                reason="insufficient_liquidity_fill",
                vwap=None,
                effective_price=None,
                best_ask=best_ask,
                size_usd=size_usd,
                trade_usd=0.0,
                fee_usd=0.0,
                shares=0.0,
                available_usd=available_usd,
                levels_used=levels_used,
            )

        vwap = trade_usd / shares
        effective_price = float(size_usd) / shares
    else:
        trade_usd = size_usd / (1.0 + fee_rate)
        fee_usd = size_usd - trade_usd

        if available_usd + 1e-6 < trade_usd:
            return BuyWalkResult(
                ok=False,
                reason=f"insufficient_liquidity (avail=${available_usd:.2f} < notional=${trade_usd:.2f})",
                vwap=None,
                effective_price=None,
                best_ask=best_ask,
                size_usd=size_usd,
                trade_usd=0.0,
                fee_usd=0.0,
                shares=0.0,
                available_usd=available_usd,
                levels_used=0,
            )

        remaining = trade_usd
        shares = 0.0
        levels_used = 0
        for lvl in eligible_asks:
            if remaining <= 1e-9:
                break
            lvl_usd = lvl.price * lvl.size
            take_usd = min(remaining, lvl_usd)
            shares += take_usd / lvl.price
            remaining -= take_usd
            levels_used += 1

        if remaining > 1e-6 or shares <= 0.0:
            return BuyWalkResult(
                ok=False,
                reason="insufficient_liquidity_fill",
                vwap=None,
                effective_price=None,
                best_ask=best_ask,
                size_usd=size_usd,
                trade_usd=0.0,
                fee_usd=0.0,
                shares=0.0,
                available_usd=available_usd,
                levels_used=levels_used,
            )

        vwap = trade_usd / shares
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
        shares=shares,
        available_usd=available_usd,
        levels_used=levels_used,
    )


def simulate_sell_vwap(
    book: Mapping[str, Any] | None,
    shares: float,
    fee_rate: float = 0.0125,
    *,
    fee_schedule_rate: float | None = 0.01,
    fee_schedule_exponent: float = 1.0,
) -> SellWalkResult:
    """Walk sorted bids from highest price downwards to sell `shares` (for early Take-Profit)."""
    if not book or shares <= 0.0:
        return SellWalkResult(
            ok=False,
            reason="empty_book_or_invalid_shares",
            vwap=None,
            best_bid=None,
            shares=shares,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=0.0,
            levels_used=0,
        )

    bids = parse_levels(book.get("bids"), ascending=False)
    if not bids:
        return SellWalkResult(
            ok=False,
            reason="empty_bids",
            vwap=None,
            best_bid=None,
            shares=shares,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=0.0,
            levels_used=0,
        )

    best_bid = bids[0].price
    available_shares = sum(lvl.size for lvl in bids)
    if available_shares + 1e-6 < shares:
        return SellWalkResult(
            ok=False,
            reason=f"insufficient_bid_liquidity (avail={available_shares:.2f} < need={shares:.2f})",
            vwap=None,
            best_bid=best_bid,
            shares=shares,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=available_shares,
            levels_used=0,
        )

    remaining = float(shares)
    gross_usd = 0.0
    schedule_fee_usd = 0.0
    levels_used = 0
    for lvl in bids:
        if remaining <= 1e-9:
            break
        take = min(remaining, lvl.size)
        gross_usd += take * lvl.price
        if fee_schedule_rate is not None:
            schedule_fee_usd += take * calc_crypto_fee_per_share(
                lvl.price, fee_schedule_rate, fee_schedule_exponent
            )
        remaining -= take
        levels_used += 1

    if remaining > 1e-6 or gross_usd <= 0.0:
        return SellWalkResult(
            ok=False,
            reason="insufficient_bid_fill",
            vwap=None,
            best_bid=best_bid,
            shares=shares,
            gross_usd=0.0,
            fee_usd=0.0,
            net_payout_usd=0.0,
            available_shares=available_shares,
            levels_used=levels_used,
        )

    vwap = gross_usd / float(shares)
    fee_usd = schedule_fee_usd if fee_schedule_rate is not None else gross_usd * max(0.0, float(fee_rate))
    net_payout_usd = max(0.0, gross_usd - fee_usd)
    return SellWalkResult(
        ok=True,
        reason="ok",
        vwap=vwap,
        best_bid=best_bid,
        shares=float(shares),
        gross_usd=gross_usd,
        fee_usd=fee_usd,
        net_payout_usd=net_payout_usd,
        available_shares=available_shares,
        levels_used=levels_used,
    )
