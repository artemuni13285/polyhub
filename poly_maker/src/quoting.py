"""Equal-Share quoting, tick rounding, deduplicated L2 orderbook parsing & quadratic Liquidity Rewards scoring."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Sequence


@dataclass(slots=True)
class OrderLevel:
    price: float
    size: float


@dataclass(slots=True)
class NormalizedOrderbook:
    """Deduplicated YES-token L2 orderbook.

    Polymarket CLOB `POST /books` returns bids ascending (best_bid = bids[-1]) and
    asks descending (best_ask = asks[-1]). We enforce this invariant defensively.
    """

    token_id: str
    bids: tuple[OrderLevel, ...]  # ascending by price -> best_bid = bids[-1]
    asks: tuple[OrderLevel, ...]  # descending by price -> best_ask = asks[-1]
    tick_size: float
    min_order_size: float = 5.0
    neg_risk: bool = False

    @property
    def best_bid(self) -> float:
        return self.bids[-1].price if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[-1].price if self.asks else 0.0

    @property
    def best_bid_size(self) -> float:
        return self.bids[-1].size if self.bids else 0.0

    @property
    def best_ask_size(self) -> float:
        return self.asks[-1].size if self.asks else 0.0

    @property
    def midpoint(self) -> float:
        if self.best_bid > 0.0 and self.best_ask > 0.0:
            return round((self.best_bid + self.best_ask) / 2.0, 6)
        return 0.0

    @property
    def spread(self) -> float:
        if self.best_bid > 0.0 and self.best_ask > 0.0:
            return round(max(0.0, self.best_ask - self.best_bid), 6)
        return 1.0

    @property
    def no_best_bid(self) -> float:
        """Best bid for NO shares = 1 - best_ask(YES)."""
        if self.best_ask <= 0.0:
            return 0.0
        return round(max(0.0, 1.0 - self.best_ask), 6)

    @property
    def no_best_ask(self) -> float:
        """Best ask for NO shares = 1 - best_bid(YES)."""
        if self.best_bid <= 0.0:
            return 0.0
        return round(max(0.0, 1.0 - self.best_bid), 6)


@dataclass(slots=True)
class EqualShareQuote:
    midpoint: float
    yes_bid: float
    yes_ask: float  # equivalent YES ask price = 1 - no_bid
    no_bid: float
    yes_shares: int
    no_shares: int
    yes_notional_usd: float
    no_notional_usd: float
    total_notional_usd: float
    tick_size: float
    offset_usd: float
    yes_eligible: bool
    no_eligible: bool
    mode: str = "TWO_SIDED"  # TWO_SIDED | UNLOAD_YES (buy NO only) | UNLOAD_NO (buy YES only) | SKIP
    reason: str = ""

    @property
    def is_quotable(self) -> bool:
        return (self.yes_shares > 0 and self.yes_eligible) or (self.no_shares > 0 and self.no_eligible)

    @property
    def is_two_sided_eligible(self) -> bool:
        return self.yes_shares > 0 and self.no_shares > 0 and self.yes_eligible and self.no_eligible


@dataclass(slots=True)
class BookCompetitionMetrics:
    midpoint: float
    q_bid_comp: float
    q_ask_comp: float
    q_comp: float
    comp_usd_in_zone: float
    comp_bid_usd: float
    comp_ask_usd: float
    qualifying_bid_levels: int
    qualifying_ask_levels: int


@dataclass(slots=True)
class RewardEstimate:
    q_our_bid: float
    q_our_ask: float
    q_our: float
    q_comp: float
    pool_share: float
    est_daily_usd: float
    est_minute_usd: float
    zero_reason: str = ""


def normalize_max_spread_usd(raw_max_spread: float | str | None) -> float:
    """Convert Polymarket `rewards.max_spread` / `rewardsMaxSpread` (cents like 4.5 or USD like 0.045) to USD."""
    if raw_max_spread is None:
        return 0.0
    try:
        val = float(raw_max_spread)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    # Polymarket API reports max_spread in cents (e.g. 3.5, 4.5, 6.5). Values > 0.5 are unambiguously cents.
    if val > 0.5:
        return round(val / 100.0, 6)
    return round(val, 6)


def normalize_tick_size(raw_tick: float | str | None) -> float:
    """Return validated market tick size (e.g. 0.001, 0.01, 0.0001)."""
    try:
        val = float(raw_tick) if raw_tick is not None else 0.01
    except (TypeError, ValueError):
        val = 0.01
    if not math.isfinite(val) or val <= 0.0 or val > 0.1:
        return 0.01
    return val


def floor_to_tick(price: float, tick_size: float) -> float:
    """Round price DOWN (outward for bids) strictly onto market tick grid."""
    t = Decimal(str(normalize_tick_size(tick_size)))
    p = Decimal(str(round(price, 8)))
    steps = (p / t).to_integral_value(rounding=ROUND_FLOOR)
    res = float(steps * t)
    lo = float(t)
    hi = round(1.0 - lo, 6)
    return round(min(max(res, lo), hi), 6)


def ceil_to_tick(price: float, tick_size: float) -> float:
    """Round price UP (outward for asks) strictly onto market tick grid."""
    t = Decimal(str(normalize_tick_size(tick_size)))
    p = Decimal(str(round(price, 8)))
    steps = (p / t).to_integral_value(rounding=ROUND_CEILING)
    res = float(steps * t)
    lo = float(t)
    hi = round(1.0 - lo, 6)
    return round(min(max(res, lo), hi), 6)


def parse_orderbook(
    raw_book: dict[str, Any] | None,
    *,
    fallback_token_id: str = "",
    fallback_tick_size: float = 0.01,
) -> NormalizedOrderbook | None:
    """Parse Polymarket CLOB `POST /books` entry with guaranteed bids[-1]=best_bid, asks[-1]=best_ask."""
    if not isinstance(raw_book, dict):
        return None
    tok = str(raw_book.get("asset_id") or raw_book.get("token_id") or fallback_token_id).strip()
    tick = normalize_tick_size(raw_book.get("tick_size") or fallback_tick_size)
    try:
        min_ord = float(raw_book.get("min_order_size") or 5.0)
    except (TypeError, ValueError):
        min_ord = 5.0

    def _parse_side(raw_levels: Any, *, ascending: bool) -> tuple[OrderLevel, ...]:
        if not isinstance(raw_levels, list):
            return ()
        agg: dict[float, float] = {}
        for lv in raw_levels:
            if not isinstance(lv, dict):
                continue
            try:
                px = float(lv.get("price", 0.0))
                sz = float(lv.get("size", 0.0))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(px) and math.isfinite(sz)):
                continue
            if 0.0 < px < 1.0 and sz > 0.0:
                key = round(px, 6)
                agg[key] = agg.get(key, 0.0) + sz
        ordered = sorted(agg.items(), key=lambda kv: kv[0], reverse=not ascending)
        return tuple(OrderLevel(price=px, size=round(sz, 6)) for px, sz in ordered)

    bids = _parse_side(raw_book.get("bids"), ascending=True)
    asks = _parse_side(raw_book.get("asks"), ascending=False)
    if not bids or not asks:
        return None

    return NormalizedOrderbook(
        token_id=tok,
        bids=bids,
        asks=asks,
        tick_size=tick,
        min_order_size=min_ord,
        neg_risk=bool(raw_book.get("neg_risk", False)),
    )


def quadratic_level_score(max_spread_usd: float, distance_usd: float, size: float, min_size: float) -> float:
    """Official Polymarket quadratic reward score S(v, s) = ((v - s) / v)^2 * size for s < v, size >= min_size."""
    if max_spread_usd <= 0.0 or size < min_size - 1e-9 or size <= 0.0:
        return 0.0
    if distance_usd < -1e-9 or distance_usd >= max_spread_usd - 1e-12:
        return 0.0
    s = max(0.0, distance_usd)
    ratio = (max_spread_usd - s) / max_spread_usd
    if ratio <= 0.0:
        return 0.0
    return (ratio * ratio) * size


def combine_two_sided_score(
    q_bid: float,
    q_ask: float,
    *,
    midpoint: float,
    c_penalty: float = 3.0,
    min_single_sided_mid: float = 0.10,
    max_single_sided_mid: float = 0.90,
) -> float:
    """Combine bid and ask quadratic scores under official Polymarket c = 3.0 rule.

    - Inside [0.10, 0.90]: Q = min(Q_bid, Q_ask) + |Q_bid - Q_ask| / c
      (gives 100% for balanced two-sided, exact 1/3 penalty for single-sided, and exact supremum
      of sum of makers on an aggregated deduplicated L2 book).
    - Outside [0.10, 0.90]: single-sided quotes earn 0 -> Q = min(Q_bid, Q_ask).
    """
    qb = max(0.0, float(q_bid))
    qa = max(0.0, float(q_ask))
    if min_single_sided_mid <= midpoint <= max_single_sided_mid:
        c = max(1.0, float(c_penalty))
        return min(qb, qa) + abs(qb - qa) / c
    return min(qb, qa)


def compute_book_competition(
    book: NormalizedOrderbook,
    *,
    max_spread_usd: float,
    min_size: float,
    c_penalty: float = 3.0,
    min_single_sided_mid: float = 0.10,
    max_single_sided_mid: float = 0.90,
) -> BookCompetitionMetrics:
    """Compute exact deduplicated L2 competitor score Q_comp and USD buffer inside reward zone (s < v).

    Uses ONLY the YES-token book because Polymarket mirrors NO bids onto YES asks (at 1 - p_no)
    and NO asks onto YES bids — avoiding any YES/NO double-counting.
    """
    mid = book.midpoint
    if mid <= 0.0 or max_spread_usd <= 0.0:
        return BookCompetitionMetrics(mid, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0)

    q_bid = 0.0
    q_ask = 0.0
    comp_bid_usd = 0.0
    comp_ask_usd = 0.0
    bid_cnt = 0
    ask_cnt = 0

    for lv in book.bids:
        if lv.price > mid + 1e-9:
            continue
        dist = mid - lv.price
        if dist >= max_spread_usd - 1e-12:
            continue
        if lv.size >= min_size - 1e-9:
            q_bid += quadratic_level_score(max_spread_usd, dist, lv.size, min_size)
            comp_bid_usd += lv.price * lv.size
            bid_cnt += 1

    for lv in book.asks:
        if lv.price < mid - 1e-9:
            continue
        dist = lv.price - mid
        if dist >= max_spread_usd - 1e-12:
            continue
        if lv.size >= min_size - 1e-9:
            q_ask += quadratic_level_score(max_spread_usd, dist, lv.size, min_size)
            # YES ask @ p == BUY NO @ (1 - p), so collateral committed is (1 - p) * size
            comp_ask_usd += (1.0 - lv.price) * lv.size
            ask_cnt += 1

    q_comp = combine_two_sided_score(
        q_bid,
        q_ask,
        midpoint=mid,
        c_penalty=c_penalty,
        min_single_sided_mid=min_single_sided_mid,
        max_single_sided_mid=max_single_sided_mid,
    )
    return BookCompetitionMetrics(
        midpoint=mid,
        q_bid_comp=round(q_bid, 6),
        q_ask_comp=round(q_ask, 6),
        q_comp=round(q_comp, 6),
        comp_usd_in_zone=round(comp_bid_usd + comp_ask_usd, 2),
        comp_bid_usd=round(comp_bid_usd, 2),
        comp_ask_usd=round(comp_ask_usd, 2),
        qualifying_bid_levels=bid_cnt,
        qualifying_ask_levels=ask_cnt,
    )


def compute_equal_share_quote(
    *,
    midpoint: float,
    max_spread_usd: float,
    tick_size: float,
    min_size: float,
    slot_capital_usd: float,
    offset_ratio: float = 0.50,
    unload_offset_ratio: float = 0.25,
    best_bid: float | None = None,
    best_ask: float | None = None,
    inv_yes_cost_usd: float = 0.0,
    inv_no_cost_usd: float = 0.0,
    inventory_skew_cap_pct: float = 0.50,
) -> EqualShareQuote:
    """Compute Equal-Share BUY YES + BUY NO limit quotes strictly outward from midpoint.

    Instead of naive 50/50 USD split (which fails `min_size` on the expensive leg when mid is skewed,
    e.g. mid=0.18), computes N = floor(avail_capital / (p_yes_bid + p_no_bid)) equal shares on BOTH legs.
    """
    tick = normalize_tick_size(tick_size)
    if midpoint <= 0.0 or midpoint >= 1.0 or max_spread_usd <= 0.0 or slot_capital_usd <= 0.0:
        return EqualShareQuote(
            midpoint=midpoint,
            yes_bid=0.0,
            yes_ask=0.0,
            no_bid=0.0,
            yes_shares=0,
            no_shares=0,
            yes_notional_usd=0.0,
            no_notional_usd=0.0,
            total_notional_usd=0.0,
            tick_size=tick,
            offset_usd=0.0,
            yes_eligible=False,
            no_eligible=False,
            mode="SKIP",
            reason="invalid_inputs",
        )

    skew_cap_usd = slot_capital_usd * max(0.05, min(0.95, float(inventory_skew_cap_pct)))
    inv_reserved = max(0.0, float(inv_yes_cost_usd)) + max(0.0, float(inv_no_cost_usd))
    avail_cap = max(0.0, slot_capital_usd - inv_reserved)

    unload_yes = inv_yes_cost_usd >= skew_cap_usd - 1e-9 and inv_yes_cost_usd > inv_no_cost_usd
    unload_no = inv_no_cost_usd >= skew_cap_usd - 1e-9 and inv_no_cost_usd > inv_yes_cost_usd

    eff_ratio = unload_offset_ratio if (unload_yes or unload_no) else offset_ratio
    offset = max_spread_usd * eff_ratio

    # Round strictly OUTWARD from midpoint to guarantee we never cross the spread
    yes_bid = floor_to_tick(midpoint - offset, tick)
    yes_ask = ceil_to_tick(midpoint + offset, tick)

    # Never cross current L2 best bid/ask
    if best_ask is not None and best_ask > 0.0 and yes_bid >= best_ask - 1e-9:
        yes_bid = floor_to_tick(best_ask - tick, tick)
    if best_bid is not None and best_bid > 0.0 and yes_ask <= best_bid + 1e-9:
        yes_ask = ceil_to_tick(best_bid + tick, tick)

    # Ensure strictly non-crossing quotes
    if yes_bid >= yes_ask - 1e-9:
        yes_bid = floor_to_tick(midpoint - tick, tick)
        yes_ask = ceil_to_tick(midpoint + tick, tick)

    no_bid = round(1.0 - yes_ask, 6)
    no_bid = floor_to_tick(no_bid, tick)
    # Re-sync yes_ask with snapped no_bid so yes_ask + no_bid == 1.0 exactly
    yes_ask = round(1.0 - no_bid, 6)

    yes_in_zone = 0.0 <= (midpoint - yes_bid) < max_spread_usd - 1e-12
    no_in_zone = 0.0 <= (yes_ask - midpoint) < max_spread_usd - 1e-12

    if avail_cap < 1.0:
        return EqualShareQuote(
            midpoint=midpoint,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            yes_shares=0,
            no_shares=0,
            yes_notional_usd=0.0,
            no_notional_usd=0.0,
            total_notional_usd=0.0,
            tick_size=tick,
            offset_usd=round(offset, 6),
            yes_eligible=False,
            no_eligible=False,
            mode="SKIP",
            reason="slot_capital_exhausted",
        )

    if unload_yes:
        # Stop buying YES; quote BUY NO closer to midpoint to pair/merge & reduce skew
        no_sh = int(math.floor(avail_cap / no_bid)) if no_bid > 0.0 else 0
        no_elig = no_in_zone and no_sh >= min_size
        no_notional = round(no_sh * no_bid, 2)
        return EqualShareQuote(
            midpoint=midpoint,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            yes_shares=0,
            no_shares=no_sh,
            yes_notional_usd=0.0,
            no_notional_usd=no_notional,
            total_notional_usd=no_notional,
            tick_size=tick,
            offset_usd=round(offset, 6),
            yes_eligible=False,
            no_eligible=no_elig,
            mode="UNLOAD_YES",
            reason="inventory_skew_cap_yes",
        )

    if unload_no:
        # Stop buying NO; quote BUY YES closer to midpoint to pair/merge & reduce skew
        yes_sh = int(math.floor(avail_cap / yes_bid)) if yes_bid > 0.0 else 0
        yes_elig = yes_in_zone and yes_sh >= min_size
        yes_notional = round(yes_sh * yes_bid, 2)
        return EqualShareQuote(
            midpoint=midpoint,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            yes_shares=yes_sh,
            no_shares=0,
            yes_notional_usd=yes_notional,
            no_notional_usd=0.0,
            total_notional_usd=yes_notional,
            tick_size=tick,
            offset_usd=round(offset, 6),
            yes_eligible=yes_elig,
            no_eligible=False,
            mode="UNLOAD_NO",
            reason="inventory_skew_cap_no",
        )

    pair_cost = yes_bid + no_bid
    if pair_cost <= 0.0 or pair_cost >= 1.0:
        return EqualShareQuote(
            midpoint=midpoint,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            yes_shares=0,
            no_shares=0,
            yes_notional_usd=0.0,
            no_notional_usd=0.0,
            total_notional_usd=0.0,
            tick_size=tick,
            offset_usd=round(offset, 6),
            yes_eligible=False,
            no_eligible=False,
            mode="SKIP",
            reason="invalid_pair_cost",
        )

    n_shares = int(math.floor(avail_cap / pair_cost))
    yes_elig = yes_in_zone and n_shares >= min_size
    no_elig = no_in_zone and n_shares >= min_size
    yes_notional = round(n_shares * yes_bid, 2)
    no_notional = round(n_shares * no_bid, 2)
    reason = ""
    if n_shares < min_size:
        reason = f"shares_below_min_size ({n_shares} < {int(min_size)})"
    elif not (yes_in_zone and no_in_zone):
        reason = "quote_outside_reward_zone"

    return EqualShareQuote(
        midpoint=midpoint,
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        no_bid=no_bid,
        yes_shares=n_shares,
        no_shares=n_shares,
        yes_notional_usd=yes_notional,
        no_notional_usd=no_notional,
        total_notional_usd=round(yes_notional + no_notional, 2),
        tick_size=tick,
        offset_usd=round(offset, 6),
        yes_eligible=yes_elig,
        no_eligible=no_elig,
        mode="TWO_SIDED" if (yes_elig and no_elig) else "SKIP",
        reason=reason,
    )


def estimate_rewards_for_quote(
    quote: EqualShareQuote,
    *,
    book_comp: BookCompetitionMetrics,
    daily_pool_usd: float,
    max_spread_usd: float,
    min_size: float,
    c_penalty: float = 3.0,
    min_single_sided_mid: float = 0.10,
    max_single_sided_mid: float = 0.90,
    paused_reason: str = "",
) -> RewardEstimate:
    """Compute our quadratic score Q_our, self-diluted pool share Q_our/(Q_comp+Q_our), and $/day + $/min."""
    if paused_reason:
        return RewardEstimate(
            q_our_bid=0.0,
            q_our_ask=0.0,
            q_our=0.0,
            q_comp=book_comp.q_comp,
            pool_share=0.0,
            est_daily_usd=0.0,
            est_minute_usd=0.0,
            zero_reason=paused_reason,
        )

    mid = book_comp.midpoint if book_comp.midpoint > 0.0 else quote.midpoint
    if mid <= 0.0 or daily_pool_usd <= 0.0 or max_spread_usd <= 0.0:
        return RewardEstimate(0.0, 0.0, 0.0, book_comp.q_comp, 0.0, 0.0, 0.0, "no_pool_or_mid")

    q_bid = (
        quadratic_level_score(max_spread_usd, mid - quote.yes_bid, float(quote.yes_shares), min_size)
        if quote.yes_shares >= min_size
        else 0.0
    )
    q_ask = (
        quadratic_level_score(max_spread_usd, quote.yes_ask - mid, float(quote.no_shares), min_size)
        if quote.no_shares >= min_size
        else 0.0
    )

    q_our = combine_two_sided_score(
        q_bid,
        q_ask,
        midpoint=mid,
        c_penalty=c_penalty,
        min_single_sided_mid=min_single_sided_mid,
        max_single_sided_mid=max_single_sided_mid,
    )

    if q_our <= 0.0:
        z_reason = quote.reason or (
            "single_sided_outside_10_90"
            if (q_bid > 0.0 or q_ask > 0.0) and not (min_single_sided_mid <= mid <= max_single_sided_mid)
            else "below_min_size_or_outside_spread"
        )
        return RewardEstimate(round(q_bid, 6), round(q_ask, 6), 0.0, book_comp.q_comp, 0.0, 0.0, 0.0, z_reason)

    denom = book_comp.q_comp + q_our
    share = (q_our / denom) if denom > 0.0 else 0.0
    est_daily = round(share * daily_pool_usd, 6)
    est_min = round(est_daily / 1440.0, 6)
    return RewardEstimate(
        q_our_bid=round(q_bid, 6),
        q_our_ask=round(q_ask, 6),
        q_our=round(q_our, 6),
        q_comp=book_comp.q_comp,
        pool_share=round(share, 8),
        est_daily_usd=est_daily,
        est_minute_usd=est_min,
        zero_reason="",
    )


def calc_taker_fee_usd(shares: float, price: float, fee_rate: float = 0.0, fee_exponent: float = 1.0) -> float:
    """Official Polymarket CLOB V2 taker fee: shares * rate * (p * (1 - p))^exponent."""
    if shares <= 0.0 or fee_rate <= 0.0 or price <= 0.0 or price >= 1.0:
        return 0.0
    base = max(0.0, price * (1.0 - price))
    return round(shares * fee_rate * (base ** fee_exponent), 6)
