from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from .config import BotConfig
from .orderbook import BuyWalkResult, inspect_book_depth, simulate_buy_vwap


def compute_effective_equity(
    cash_usd: float,
    open_cost_usd: float,
    open_mtm_value_usd: float | None = None,
) -> float:
    """Compute conservative compounding capital base: min(realized_equity, mtm_equity)."""
    realized = max(0.0, float(cash_usd) + float(open_cost_usd))
    if open_mtm_value_usd is None or not math.isfinite(float(open_mtm_value_usd)):
        return realized
    mtm = max(0.0, float(cash_usd) + float(open_mtm_value_usd))
    return min(realized, mtm)


@dataclass(frozen=True, slots=True)
class WeatherSizingLimits:
    ok: bool
    min_position_usd: float
    max_position_usd: float
    max_event_exposure_usd: float
    max_city_total_exposure_usd: float
    max_total_exposure_usd: float
    min_cash_reserve_usd: float
    reason: str = "ok"


def resolve_weather_sizing_limits(current_equity_usd: float, cfg: BotConfig) -> WeatherSizingLimits:
    """Resolve dynamic percentage limits (no upper USD cap) or legacy fixed USD limits."""
    eq = max(0.0, float(current_equity_usd))
    if str(getattr(cfg, "sizing_mode", "fixed")).strip().lower() == "percent":
        floor_usd = max(0.0, float(getattr(cfg, "min_order_usd", 5.0)))
        max_floor_pct = float(getattr(cfg, "min_order_max_equity_pct", 0.05))
        if eq <= 0.0:
            return WeatherSizingLimits(False, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "non_positive_effective_equity")
        if floor_usd > 0.0 and max_floor_pct > 0.0 and floor_usd > max_floor_pct * eq + 1e-9:
            return WeatherSizingLimits(
                ok=False,
                min_position_usd=0.0,
                max_position_usd=0.0,
                max_event_exposure_usd=0.0,
                max_city_total_exposure_usd=0.0,
                max_total_exposure_usd=round(eq * cfg.max_total_exposure_pct, 2),
                min_cash_reserve_usd=round(eq * cfg.min_cash_reserve_pct, 2),
                reason=(
                    f"min_order_exceeds_{max_floor_pct*100:.0f}pct_equity "
                    f"(${floor_usd:.2f} > ${max_floor_pct*eq:.2f} at eq=${eq:.2f})"
                ),
            )
        min_pos = max(floor_usd, eq * max(0.0, float(cfg.min_position_pct)))
        max_pos = max(min_pos, eq * max(0.0, float(cfg.max_position_pct)))
        hard_cap = getattr(cfg, "hard_max_order_usd", None)
        if hard_cap is not None and float(hard_cap) > 0.0:
            max_pos = min(max_pos, float(hard_cap))
            min_pos = min(min_pos, max_pos)
        max_event = max(max_pos, eq * max(0.0, float(cfg.max_event_exposure_pct)))
        city_pct = float(getattr(cfg, "max_city_total_exposure_pct", 0.0) or 0.0)
        max_city = round(eq * city_pct, 2) if city_pct > 0.0 else 0.0
        return WeatherSizingLimits(
            ok=True,
            min_position_usd=round(min_pos, 2),
            max_position_usd=round(max_pos, 2),
            max_event_exposure_usd=round(max_event, 2),
            max_city_total_exposure_usd=max_city,
            max_total_exposure_usd=round(eq * cfg.max_total_exposure_pct, 2),
            min_cash_reserve_usd=round(eq * cfg.min_cash_reserve_pct, 2),
            reason="ok",
        )

    return WeatherSizingLimits(
        ok=True,
        min_position_usd=float(cfg.min_position_usd),
        max_position_usd=float(cfg.max_position_usd),
        max_event_exposure_usd=float(cfg.max_event_exposure_usd),
        max_city_total_exposure_usd=float(getattr(cfg, "max_city_total_exposure_usd", 0.0) or 0.0),
        max_total_exposure_usd=float(cfg.max_total_exposure_usd),
        min_cash_reserve_usd=float(cfg.min_cash_reserve_usd),
        reason="ok",
    )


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
    side: str = "YES",
) -> TradeEvaluation:
    """Evaluate a YES or NO side with strict execution discipline, NO-corridor, and dynamic % sizing."""
    limits = resolve_weather_sizing_limits(current_equity_usd, cfg)
    depth = inspect_book_depth(book, max_ask_slippage_abs=cfg.max_ask_slippage_abs)
    ref_vwap = depth.best_ask
    ref_eff = calc_effective_price(ref_vwap, cfg.taker_fee_rate) if ref_vwap is not None else None
    ref_edge = calc_net_edge(p_side, ref_eff) if ref_eff is not None else None

    if not limits.ok:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=limits.reason,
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

    is_no_side = str(side or "YES").strip().upper() == "NO"
    price_lo = float(getattr(cfg, "min_no_vwap_price", 0.50)) if is_no_side else float(cfg.min_vwap_price)
    price_hi = float(getattr(cfg, "max_no_vwap_price", 0.70)) if is_no_side else float(cfg.max_vwap_price)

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

    # 2. Minimum depth within best_ask + 2¢ (>= min_position_usd)
    if depth.depth_within_cap_usd + 1e-6 < limits.min_position_usd:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=(
                f"shallow_depth_2c (avail=${depth.depth_within_cap_usd:.2f} < "
                f"${limits.min_position_usd:.2f} within ask+{cfg.max_ask_slippage_abs:.2f})"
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
        size_usd=limits.min_position_usd,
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

    if probe.vwap < price_lo - 1e-9 or probe.vwap > price_hi + 1e-9:
        tag = "no_price_corridor" if is_no_side else "price_corridor"
        return TradeEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"{tag} (vwap={probe.vwap:.4f} not in [{price_lo:.2f}, {price_hi:.2f}])",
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

    # 4. Quarter-Kelly auto-sized to depth within best_ask + 2¢ & dynamic portfolio headroom
    kelly_usd = calc_quarter_kelly_size_usd(
        p_side=p_side,
        effective_price=probe.effective_price,
        current_equity_usd=current_equity_usd,
        kelly_fraction=cfg.kelly_fraction,
        min_position_usd=limits.min_position_usd,
        max_position_usd=limits.max_position_usd,
    )

    event_headroom = max(0.0, limits.max_event_exposure_usd - current_event_exposure_usd)
    total_headroom = max(0.0, limits.max_total_exposure_usd - current_total_exposure_usd)
    cash_headroom = max(0.0, cash_usd - limits.min_cash_reserve_usd)
    city_cap = limits.max_city_total_exposure_usd
    if city_cap > 0.0:
        city_headroom = max(0.0, city_cap - current_city_exposure_usd)
        if city_headroom < limits.min_position_usd - 1e-9:
            return TradeEvaluation(
                eligible=False,
                action="SKIP_FILTER",
                reason=(
                    f"city_total_exposure_cap (city_exp=${current_city_exposure_usd:.2f}, "
                    f"city_left=${city_headroom:.2f} < ${limits.min_position_usd:.2f}, cap=${city_cap:.2f})"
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

    if portfolio_headroom < limits.min_position_usd - 1e-9:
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
    final_size = min(final_size, limits.max_position_usd)

    if final_size < limits.min_position_usd - 1e-9:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=f"sized_below_min (size=${final_size:.2f} < ${limits.min_position_usd:.2f})",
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
        min_position_usd=limits.min_position_usd,
        max_position_usd=limits.max_position_usd,
    )
    refined_size = round(min(refined_kelly, depth_capped_usd, portfolio_headroom, limits.max_position_usd), 2)
    if refined_size >= limits.min_position_usd and abs(refined_size - final_size) >= 0.50:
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

    if walk.vwap < price_lo - 1e-9 or walk.vwap > price_hi + 1e-9:
        tag = "no_price_corridor_at_size" if is_no_side else "price_corridor_at_size"
        return TradeEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"{tag} (vwap={walk.vwap:.4f} for ${final_size:.2f})",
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
