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
    best_bid: float | None = None
    relative_spread_pct: float | None = None
    skip_action: str | None = None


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


def calc_min_buy_price(
    wallet_price: float,
    max_negative_slippage_pct: float,
) -> float:
    """Return the minimum acceptable execution price for a given negative slippage cap (e.g. 0.25 -> -25%)."""
    if wallet_price <= 0.0 or max_negative_slippage_pct <= 0.0:
        return 0.0
    return max(0.0, wallet_price * (1.0 - max_negative_slippage_pct))


def calc_relative_spread(
    best_bid: float | None,
    best_ask: float | None,
) -> float | None:
    """Compute relative bid-ask spread `(best_ask - best_bid) / mid` as a fraction (e.g. 0.08 = 8%)."""
    if best_bid is None or best_ask is None or best_bid <= 0.0 or best_ask <= 0.0:
        return None
    mid = (best_ask + best_bid) / 2.0
    if mid <= 0.0:
        return None
    if best_ask <= best_bid:
        return 0.0
    return (best_ask - best_bid) / mid


def schedule_fee_per_share(price: float, rate: float, exponent: float = 1.0) -> float:
    """Polymarket CLOB V2/V3 taker fee per share: `rate * (p * (1 - p)) ** exponent` (Gamma `feeSchedule`)."""
    p = max(0.0, min(1.0, float(price)))
    return max(0.0, float(rate)) * (p * (1.0 - p)) ** max(0.0, float(exponent))


def simulate_buy_from_book(
    book: Mapping[str, Any],
    order_usd: float,
    wallet_price: float,
    fee_rate: float,
    max_slippage_pct: float,
    max_slippage_abs: float,
    *,
    min_exec_price: float | None = None,
    max_exec_price: float | None = None,
    max_negative_slippage_pct: float | None = None,
    max_relative_spread_pct: float | None = None,
    fee_schedule_rate: float | None = None,
    fee_schedule_exponent: float = 1.0,
) -> BuySimulationResult:
    """Walk CLOB asks from lowest (best) price upwards to compute realistic VWAP & enforce entry guards.

    Fee model: `order_usd` (e.g. $60) is debited from cash; `fee_usd = order_usd * fee_rate`
    is deducted from the entry budget, and `net_usd = order_usd - fee_usd` buys shares
    at the live orderbook VWAP. Liquidity is verified against the full `order_usd` depth.
    When `fee_schedule_rate` is given (Paper parity with Live), the fee follows the real
    CLOB V2/V3 formula `rate * (p*(1-p))**exp * shares` at the full-order VWAP instead of
    the flat `fee_rate`.

    Entry guards (P0-1 / P1-6, optional for backwards compatibility with unit callers):
    - `max_relative_spread_pct`: reject if `best_bid <= 0` or `(best_ask - best_bid)/mid > max` (`SKIP_WIDE_SPREAD`).
    - `min_exec_price` / `max_exec_price`: enforce `[min, max]` corridor on BOTH `best_ask` and `vwap_price`
      (`SKIP_PRICE_LOW` / `SKIP_PRICE_HIGH`).
    - `max_negative_slippage_pct`: reject if `vwap_price < wallet_price * (1 - max_negative_slippage_pct)`
      (`SKIP_PRICE_MISMATCH`).
    """
    asks = parse_levels(book.get("asks", []), ascending=True)
    bids = parse_levels(book.get("bids", []), ascending=False)
    best_bid = bids[0].price if bids else None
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
            best_bid=best_bid,
            relative_spread_pct=None,
            skip_action="SKIP_SLIPPAGE",
        )

    best_ask = asks[0].price
    rel_spread = calc_relative_spread(best_bid, best_ask)
    total_available_usd = sum(lvl.price * lvl.size for lvl in asks)

    # Guard 1: Relative bid-ask spread filter (P0-1 / P1-6)
    if max_relative_spread_pct is not None and max_relative_spread_pct > 0.0:
        if best_bid is None or best_bid <= 0.0:
            return BuySimulationResult(
                ok=False,
                reason=f"wide_spread (no_live_bid, best_ask=${best_ask:.4f})",
                vwap_price=None,
                best_ask=best_ask,
                shares=0.0,
                gross_usd=order_usd,
                net_usd=0.0,
                fee_usd=0.0,
                slippage_pct=None,
                max_allowed_price=max_allowed,
                available_usd=total_available_usd,
                levels_used=0,
                best_bid=best_bid,
                relative_spread_pct=None,
                skip_action="SKIP_WIDE_SPREAD",
            )
        if rel_spread is None or rel_spread > max_relative_spread_pct + 1e-12:
            sp_pct = (rel_spread * 100.0) if rel_spread is not None else 100.0
            return BuySimulationResult(
                ok=False,
                reason=(
                    f"wide_spread (bid=${best_bid:.4f}, ask=${best_ask:.4f}, "
                    f"spread={sp_pct:.2f}% > max={max_relative_spread_pct * 100.0:.1f}%)"
                ),
                vwap_price=None,
                best_ask=best_ask,
                shares=0.0,
                gross_usd=order_usd,
                net_usd=0.0,
                fee_usd=0.0,
                slippage_pct=None,
                max_allowed_price=max_allowed,
                available_usd=total_available_usd,
                levels_used=0,
                best_bid=best_bid,
                relative_spread_pct=rel_spread,
                skip_action="SKIP_WIDE_SPREAD",
            )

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
            best_bid=best_bid,
            relative_spread_pct=rel_spread,
            skip_action="SKIP_SLIPPAGE",
        )

    if fee_schedule_rate is not None and check_shares > 0.0:
        # Real V2/V3 fee: per-share fee f(p) at full-order VWAP p; order_usd = net + fee with
        # fee = shares * f(p) and shares = net / p  ->  fee = order_usd * (f/p) / (1 + f/p)
        p_est = order_usd / check_shares
        frac = schedule_fee_per_share(p_est, fee_schedule_rate, fee_schedule_exponent) / p_est if p_est > 0 else 0.0
        fee_usd = order_usd * frac / (1.0 + frac)
    else:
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

    # Guard 2: Actual execution price corridor on BOTH best_ask and vwap_price (P0-1)
    if min_exec_price is not None and min_exec_price > 0.0:
        if best_ask < min_exec_price - 1e-12 or vwap_price < min_exec_price - 1e-12:
            return BuySimulationResult(
                ok=False,
                reason=(
                    f"exec_price_low (best_ask=${best_ask:.4f}, vwap=${vwap_price:.4f} < "
                    f"min=${min_exec_price:.2f}, whale=${wallet_price:.4f}, dev={slippage_pct:+.2f}%)"
                ),
                vwap_price=vwap_price,
                best_ask=best_ask,
                shares=0.0,
                gross_usd=order_usd,
                net_usd=net_usd,
                fee_usd=fee_usd,
                slippage_pct=slippage_pct,
                max_allowed_price=max_allowed,
                available_usd=total_available_usd,
                levels_used=net_levels_used,
                worst_ask=worst_ask,
                best_bid=best_bid,
                relative_spread_pct=rel_spread,
                skip_action="SKIP_PRICE_LOW",
            )

    if max_exec_price is not None and max_exec_price > 0.0:
        if best_ask > max_exec_price + 1e-12 or vwap_price > max_exec_price + 1e-12:
            return BuySimulationResult(
                ok=False,
                reason=(
                    f"exec_price_high (best_ask=${best_ask:.4f}, vwap=${vwap_price:.4f} > "
                    f"max=${max_exec_price:.2f}, whale=${wallet_price:.4f}, dev={slippage_pct:+.2f}%)"
                ),
                vwap_price=vwap_price,
                best_ask=best_ask,
                shares=0.0,
                gross_usd=order_usd,
                net_usd=net_usd,
                fee_usd=fee_usd,
                slippage_pct=slippage_pct,
                max_allowed_price=max_allowed,
                available_usd=total_available_usd,
                levels_used=net_levels_used,
                worst_ask=worst_ask,
                best_bid=best_bid,
                relative_spread_pct=rel_spread,
                skip_action="SKIP_PRICE_HIGH",
            )

    # Guard 3: Negative slippage / severe price mismatch cap (P0-1)
    if max_negative_slippage_pct is not None and max_negative_slippage_pct > 0.0 and wallet_price > 0.0:
        min_allowed_from_whale = calc_min_buy_price(wallet_price, max_negative_slippage_pct)
        if vwap_price < min_allowed_from_whale - 1e-12:
            return BuySimulationResult(
                ok=False,
                reason=(
                    f"price_mismatch (whale=${wallet_price:.4f}, vwap=${vwap_price:.4f}, "
                    f"dev={slippage_pct:+.2f}% < -{max_negative_slippage_pct * 100.0:.1f}%)"
                ),
                vwap_price=vwap_price,
                best_ask=best_ask,
                shares=0.0,
                gross_usd=order_usd,
                net_usd=net_usd,
                fee_usd=fee_usd,
                slippage_pct=slippage_pct,
                max_allowed_price=max_allowed,
                available_usd=total_available_usd,
                levels_used=net_levels_used,
                worst_ask=worst_ask,
                best_bid=best_bid,
                relative_spread_pct=rel_spread,
                skip_action="SKIP_PRICE_MISMATCH",
            )

    # Guard 4: Strict positive slippage check (using the more conservative of full-order VWAP and net VWAP)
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
            worst_ask=worst_ask,
            best_bid=best_bid,
            relative_spread_pct=rel_spread,
            skip_action="SKIP_SLIPPAGE",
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
        best_bid=best_bid,
        relative_spread_pct=rel_spread,
        skip_action=None,
    )


def simulate_sell_from_book(
    book: Mapping[str, Any],
    shares_to_sell: float,
    wallet_price: float,
    fee_rate: float,
    *,
    fee_schedule_rate: float | None = None,
    fee_schedule_exponent: float = 1.0,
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
    if fee_schedule_rate is not None:
        fee_usd = schedule_fee_per_share(vwap_price, fee_schedule_rate, fee_schedule_exponent) * sold_shares
    else:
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
