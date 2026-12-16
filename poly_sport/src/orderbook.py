"""CLOB orderbook VWAP, spread, depth, and slippage simulation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class BookSimulation:
    ok: bool
    reason: str = ""
    best_bid: float = 0.0
    best_ask: float = 0.0
    spread: float = 0.0
    vwap_price: float = 0.0
    effective_price: float = 0.0
    shares: float = 0.0
    fee_usd: float = 0.0
    book_liquidity_usd: float = 0.0
    levels_used: int = 0


def calc_sport_fee_per_share(
    price: float,
    rate: float = 0.05,
    exponent: float = 1.0,
) -> float:
    """Polymarket CLOB sports_fees_v3 taker fee per share: `rate * (p * (1 - p)) ** exponent`."""
    p = max(0.0, min(1.0, float(price)))
    return max(0.0, float(rate)) * (p * (1.0 - p)) ** max(0.0, float(exponent))


def simulate_buy_from_orderbook(
    book: dict[str, Any] | None,
    notional_usd: float,
    taker_fee_rate: float = 0.0125,
    max_spread: float = 0.04,
    max_ask_slippage_abs: float = 0.025,
    min_book_liquidity_usd: float = 150.0,
    min_entry_price: float = 0.15,
    max_entry_price: float = 0.85,
    *,
    fee_schedule_rate: float | None = 0.05,
    fee_schedule_exponent: float = 1.0,
) -> BookSimulation:
    if not book or not isinstance(book, dict):
        return BookSimulation(ok=False, reason="SKIP_LIQUIDITY")

    raw_asks = book.get("asks") or []
    raw_bids = book.get("bids") or []
    asks: list[tuple[float, float]] = []
    bids: list[tuple[float, float]] = []

    for lvl in raw_asks:
        try:
            p = float(lvl["price"])
            sz = float(lvl["size"])
            if 0.0 < p < 1.0 and sz > 0.0:
                asks.append((p, sz))
        except (KeyError, TypeError, ValueError):
            continue

    for lvl in raw_bids:
        try:
            p = float(lvl["price"])
            sz = float(lvl["size"])
            if 0.0 < p < 1.0 and sz > 0.0:
                bids.append((p, sz))
        except (KeyError, TypeError, ValueError):
            continue

    if not asks or not bids:
        return BookSimulation(ok=False, reason="SKIP_LIQUIDITY")

    asks.sort(key=lambda x: x[0])
    bids.sort(key=lambda x: x[0], reverse=True)
    best_ask = asks[0][0]
    best_bid = bids[0][0]
    spread = best_ask - best_bid

    if spread < -1e-6 or spread > max_spread + 1e-9:
        return BookSimulation(
            ok=False,
            reason="SKIP_SPREAD",
            best_bid=best_bid,
            best_ask=best_ask,
            spread=spread,
        )

    # Measure top-of-book ask liquidity within max_ask_slippage_abs of best_ask
    usable_liq_usd = sum(
        p * sz for p, sz in asks if p <= best_ask + max_ask_slippage_abs + 1e-9
    )
    if usable_liq_usd < min_book_liquidity_usd - 1e-6:
        return BookSimulation(
            ok=False,
            reason="SKIP_LIQUIDITY",
            best_bid=best_bid,
            best_ask=best_ask,
            spread=spread,
            book_liquidity_usd=usable_liq_usd,
        )

    # Walk asks using real Polymarket CLOB sports_fees_v3 curve (rate * (p*(1-p))^exp per share)
    # when fee_schedule_rate is provided; falls back to legacy flat taker_fee_rate only if None.
    total_shares = 0.0
    levels_used = 0
    if fee_schedule_rate is not None:
        remaining_cash = float(notional_usd)
        net_spend = 0.0
        fee_usd = 0.0
        for p, sz in asks:
            if remaining_cash <= 1e-9:
                break
            fee_ps = calc_sport_fee_per_share(p, rate=fee_schedule_rate, exponent=fee_schedule_exponent)
            cost_ps = p + fee_ps
            lvl_cash = sz * cost_ps
            take_cash = min(remaining_cash, lvl_cash)
            take_shares = take_cash / cost_ps
            total_shares += take_shares
            net_spend += take_shares * p
            fee_usd += take_shares * fee_ps
            remaining_cash -= take_cash
            levels_used += 1
        unfilled = remaining_cash
    else:
        net_spend = notional_usd / (1.0 + taker_fee_rate)
        fee_usd = notional_usd - net_spend
        remaining_usd = net_spend
        for p, sz in asks:
            if remaining_usd <= 1e-9:
                break
            lvl_usd = p * sz
            take_usd = min(remaining_usd, lvl_usd)
            total_shares += take_usd / p
            remaining_usd -= take_usd
            levels_used += 1
        unfilled = remaining_usd

    if unfilled > 1e-4 or total_shares <= 0.0:
        return BookSimulation(
            ok=False,
            reason="SKIP_LIQUIDITY",
            best_bid=best_bid,
            best_ask=best_ask,
            spread=spread,
            book_liquidity_usd=usable_liq_usd,
        )

    vwap = net_spend / total_shares
    if (vwap - best_ask) > max_ask_slippage_abs + 1e-9:
        return BookSimulation(
            ok=False,
            reason="SKIP_SLIPPAGE",
            best_bid=best_bid,
            best_ask=best_ask,
            spread=spread,
            vwap_price=vwap,
            book_liquidity_usd=usable_liq_usd,
        )

    effective_price = notional_usd / total_shares
    if effective_price < min_entry_price or effective_price > max_entry_price:
        return BookSimulation(
            ok=False,
            reason="SKIP_FILTER",
            best_bid=best_bid,
            best_ask=best_ask,
            spread=spread,
            vwap_price=vwap,
            effective_price=effective_price,
            book_liquidity_usd=usable_liq_usd,
        )

    return BookSimulation(
        ok=True,
        reason="ok",
        best_bid=best_bid,
        best_ask=best_ask,
        spread=spread,
        vwap_price=vwap,
        effective_price=effective_price,
        shares=total_shares,
        fee_usd=fee_usd,
        book_liquidity_usd=usable_liq_usd,
        levels_used=levels_used,
    )
