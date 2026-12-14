from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .config import BotConfig
from .orderbook import BuyWalkResult, inspect_book_depth, simulate_buy_vwap


def calc_effective_price(vwap: float, taker_fee_rate: float = 0.0125) -> float:
    return vwap * (1.0 + taker_fee_rate)


def calc_net_edge(p_side: float, effective_price: float) -> float:
    return p_side - effective_price


def calc_quarter_kelly_size_usd(
    p_side: float,
    effective_price: float,
    current_equity_usd: float,
    kelly_fraction: float = 0.25,
    min_position_usd: float = 15.0,
    max_position_usd: float = 60.0,
) -> float:
    """Compute quarter-Kelly stake clamped to [min_position_usd, max_position_usd]."""
    if effective_price <= 0.0 or effective_price >= 1.0 or current_equity_usd <= 0.0:
        return 0.0
    net_edge = p_side - effective_price
    if net_edge <= 0.0:
        return 0.0
    f_kelly = kelly_fraction * net_edge / (1.0 - effective_price)
    raw_size = f_kelly * current_equity_usd
    return max(min_position_usd, min(max_position_usd, raw_size))


@dataclass(slots=True)
class TradeEvaluation:
    eligible: bool
    action: str  # "BUY" | "SKIP_SPREAD" | "SKIP_LIQUIDITY" | "SKIP_SUSPECT_EDGE" | "SKIP_EDGE" | "SKIP_FILTER"
    reason: str
    p_side: float
    vwap: float | None
    effective_price: float | None
    net_edge: float | None
    spread: float | None
    depth_within_2c_usd: float
    size_usd: float
    shares: float
    fee_usd: float
    available_usd: float


def evaluate_side_entry(
    book: Mapping[str, Any] | None,
    p_side: float,
    current_equity_usd: float,
    cash_usd: float,
    current_event_exposure_usd: float,
    current_total_exposure_usd: float,
    cfg: BotConfig,
    horizon_days: int = 1,
    has_fresh_metar: bool = False,
    current_city_exposure_usd: float = 0.0,
) -> TradeEvaluation:
    """Evaluate a YES or NO side with strict execution discipline and suspect-edge guard.

    Order of checks:
      1) Spread filter: `best_ask - best_bid <= cfg.max_spread` (5¢) -> else SKIP_SPREAD.
      2) Depth within `best_ask + 2¢` >= `min_position_usd` ($15) -> else SKIP_LIQUIDITY.
      3) Probe VWAP at `min_position_usd` inside `best_ask + 2¢`:
         - Price corridor: `0.15 <= vwap <= 0.82` -> else SKIP_FILTER
         - Minimum net edge: `>= 0.08` -> else SKIP_EDGE
         - Suspect edge ceiling: `<= 0.25` (+1d/+2d) or `<= 0.40` (0d + fresh METAR) -> else SKIP_SUSPECT_EDGE
      4) Auto-size: `size_usd = min(kelly_size_usd, depth_within_2c_usd, event/portfolio/cash headroom)`
         (clamped to `[$15, $60]`).
      5) Re-walk asks strictly within `best_ask + 2¢` for final `size_usd`, re-verify corridor & edge.
    """
    depth = inspect_book_depth(book, max_ask_slippage_abs=cfg.max_ask_slippage_abs)
    ref_vwap = depth.best_ask
    ref_eff = calc_effective_price(ref_vwap, cfg.taker_fee_rate) if ref_vwap is not None else None
    ref_edge = calc_net_edge(p_side, ref_eff) if ref_eff is not None else None

    # 1. Spread check (<= 5¢)
    if depth.best_ask is None:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason="empty_asks",
            p_side=p_side,
            vwap=None,
            effective_price=None,
            net_edge=None,
            spread=None,
            depth_within_2c_usd=0.0,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=0.0,
        )

    if depth.best_bid is None or depth.spread is None or depth.spread > cfg.max_spread + 1e-9:
        spr_txt = f"{depth.spread:.4f}" if depth.spread is not None else "no_bid"
        return TradeEvaluation(
            eligible=False,
            action="SKIP_SPREAD",
            reason=f"spread_exceeded ({spr_txt} > {cfg.max_spread:.2f})",
            p_side=p_side,
            vwap=ref_vwap,
            effective_price=ref_eff,
            net_edge=ref_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    # 2. Minimum depth within best_ask + 2¢ (>= $15)
    if depth.depth_within_cap_usd + 1e-6 < cfg.min_position_usd:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=(
                f"shallow_depth_2c (avail=${depth.depth_within_cap_usd:.2f} < "
                f"${cfg.min_position_usd:.2f} within ask+{cfg.max_ask_slippage_abs:.2f})"
            ),
            p_side=p_side,
            vwap=ref_vwap,
            effective_price=ref_eff,
            net_edge=ref_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    # 3. Probe walk at min_position_usd strictly inside best_ask + 2¢
    probe: BuyWalkResult = simulate_buy_vwap(
        book,
        size_usd=cfg.min_position_usd,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
    )
    if not probe.ok or probe.vwap is None or probe.effective_price is None:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=probe.reason,
            p_side=p_side,
            vwap=ref_vwap,
            effective_price=ref_eff,
            net_edge=ref_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    probe_edge = calc_net_edge(p_side, probe.effective_price)
    max_edge_cap = cfg.max_edge_for_horizon(horizon_days, has_fresh_metar)

    if probe.vwap < cfg.min_vwap_price or probe.vwap > cfg.max_vwap_price:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"price_corridor (vwap={probe.vwap:.4f} not in [{cfg.min_vwap_price:.2f}, {cfg.max_vwap_price:.2f}])",
            p_side=p_side,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=probe_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    if probe_edge < cfg.min_net_edge:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_EDGE",
            reason=f"edge_below_min ({probe_edge*100:.2f}% < {cfg.min_net_edge*100:.1f}%)",
            p_side=p_side,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=probe_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    if probe_edge > max_edge_cap + 1e-9:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_SUSPECT_EDGE",
            reason=f"suspect_edge ({probe_edge*100:.2f}% > {max_edge_cap*100:.0f}% cap for +{horizon_days}d)",
            p_side=p_side,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=probe_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    # 4. Quarter-Kelly auto-sized to depth within best_ask + 2¢ & portfolio headroom
    kelly_usd = calc_quarter_kelly_size_usd(
        p_side=p_side,
        effective_price=probe.effective_price,
        current_equity_usd=current_equity_usd,
        kelly_fraction=cfg.kelly_fraction,
        min_position_usd=cfg.min_position_usd,
        max_position_usd=cfg.max_position_usd,
    )

    event_headroom = max(0.0, cfg.max_event_exposure_usd - current_event_exposure_usd)
    total_headroom = max(0.0, cfg.max_total_exposure_usd - current_total_exposure_usd)
    cash_headroom = max(0.0, cash_usd - cfg.min_cash_reserve_usd)
    city_cap = float(getattr(cfg, "max_city_total_exposure_usd", 0.0) or 0.0)
    if city_cap > 0.0:
        city_headroom = max(0.0, city_cap - current_city_exposure_usd)
        if city_headroom < cfg.min_position_usd - 1e-9:
            return TradeEvaluation(
                eligible=False,
                action="SKIP_FILTER",
                reason=(
                    f"city_total_exposure_cap (city_exp=${current_city_exposure_usd:.2f}, "
                    f"city_left=${city_headroom:.2f} < ${cfg.min_position_usd:.2f}, cap=${city_cap:.2f})"
                ),
                p_side=p_side,
                vwap=probe.vwap,
                effective_price=probe.effective_price,
                net_edge=probe_edge,
                spread=depth.spread,
                depth_within_2c_usd=depth.depth_within_cap_usd,
                size_usd=0.0,
                shares=0.0,
                fee_usd=0.0,
                available_usd=depth.depth_within_cap_usd,
            )
        portfolio_headroom = min(event_headroom, city_headroom, total_headroom, cash_headroom)
    else:
        portfolio_headroom = min(event_headroom, total_headroom, cash_headroom)

    if portfolio_headroom < cfg.min_position_usd - 1e-9:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=(
                f"exposure_or_cash_cap (event_left=${event_headroom:.2f}, "
                f"port_left=${total_headroom:.2f}, cash_left=${cash_headroom:.2f})"
            ),
            p_side=p_side,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=probe_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    # Auto-size under available depth within +2¢ (floor down to cents so walk always succeeds)
    depth_capped_usd = int(depth.depth_within_cap_usd * 100.0) / 100.0
    final_size = round(min(kelly_usd, depth_capped_usd, portfolio_headroom), 2)
    final_size = min(final_size, cfg.max_position_usd)

    if final_size < cfg.min_position_usd - 1e-9:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=f"sized_below_min (size=${final_size:.2f} < ${cfg.min_position_usd:.2f})",
            p_side=p_side,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=probe_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    # 5. Final VWAP walk strictly within best_ask + 2¢ on actual size_usd
    walk = simulate_buy_vwap(
        book,
        size_usd=final_size,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
    )
    if not walk.ok or walk.vwap is None or walk.effective_price is None:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=walk.reason,
            p_side=p_side,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=probe_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=final_size,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    # Refine Kelly once if slight slippage within +2¢ shifted effective_price
    refined_kelly = calc_quarter_kelly_size_usd(
        p_side=p_side,
        effective_price=walk.effective_price,
        current_equity_usd=current_equity_usd,
        kelly_fraction=cfg.kelly_fraction,
        min_position_usd=cfg.min_position_usd,
        max_position_usd=cfg.max_position_usd,
    )
    refined_size = round(min(refined_kelly, depth_capped_usd, portfolio_headroom, cfg.max_position_usd), 2)
    if refined_size >= cfg.min_position_usd and abs(refined_size - final_size) >= 0.50:
        walk2 = simulate_buy_vwap(
            book,
            size_usd=refined_size,
            fee_rate=cfg.taker_fee_rate,
            max_ask_slippage_abs=cfg.max_ask_slippage_abs,
        )
        if walk2.ok and walk2.vwap is not None and walk2.effective_price is not None:
            walk = walk2
            final_size = refined_size

    final_edge = calc_net_edge(p_side, walk.effective_price)

    if walk.vwap < cfg.min_vwap_price or walk.vwap > cfg.max_vwap_price:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"price_corridor_at_size (vwap={walk.vwap:.4f} for ${final_size:.2f})",
            p_side=p_side,
            vwap=walk.vwap,
            effective_price=walk.effective_price,
            net_edge=final_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=final_size,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    if final_edge < cfg.min_net_edge:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_EDGE",
            reason=f"edge_after_slippage ({final_edge*100:.2f}% < {cfg.min_net_edge*100:.1f}%)",
            p_side=p_side,
            vwap=walk.vwap,
            effective_price=walk.effective_price,
            net_edge=final_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=final_size,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    if final_edge > max_edge_cap + 1e-9:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_SUSPECT_EDGE",
            reason=f"suspect_edge ({final_edge*100:.2f}% > {max_edge_cap*100:.0f}% cap for +{horizon_days}d)",
            p_side=p_side,
            vwap=walk.vwap,
            effective_price=walk.effective_price,
            net_edge=final_edge,
            spread=depth.spread,
            depth_within_2c_usd=depth.depth_within_cap_usd,
            size_usd=final_size,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    return TradeEvaluation(
        eligible=True,
        action="BUY",
        reason="ok",
        p_side=p_side,
        vwap=walk.vwap,
        effective_price=walk.effective_price,
        net_edge=final_edge,
        spread=depth.spread,
        depth_within_2c_usd=depth.depth_within_cap_usd,
        size_usd=final_size,
        shares=walk.shares,
        fee_usd=walk.fee_usd,
        available_usd=depth.depth_within_cap_usd,
    )
