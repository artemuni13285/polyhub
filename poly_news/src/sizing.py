from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .config import ExecutionConfig
from .orderbook import inspect_book_depth, simulate_buy_vwap, simulate_sell_bids_vwap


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
    action: str  # "BUY" | "SKIP_SPREAD" | "SKIP_LIQUIDITY" | "SKIP_EDGE"
    reason: str
    event_type: str
    adjusted_prob: float
    vwap: float | None
    effective_price: float | None
    net_edge: float | None
    spread: float | None
    depth_within_cap_usd: float
    size_usd: float
    shares: float
    fee_usd: float
    available_usd: float


@dataclass(slots=True)
class TakeProfitEvaluation:
    should_exit: bool
    reason: str
    best_bid: float | None
    sell_vwap: float | None
    gross_proceeds_usd: float
    fee_usd: float
    net_proceeds_usd: float
    net_pnl_usd: float
    net_profit_pct: float


def _check_event_thresholds(
    event_type: str,
    adjusted_prob: float,
    vwap: float,
    effective_price: float,
    cfg: ExecutionConfig,
) -> tuple[bool, str]:
    net_edge = calc_net_edge(adjusted_prob, effective_price)
    if event_type == "CONFIRMED_RESOLUTION":
        if adjusted_prob < cfg.confirmed_min_prob - 1e-9:
            return False, f"confirmed_prob_too_low ({adjusted_prob:.3f} < {cfg.confirmed_min_prob:.2f})"
        if vwap > cfg.confirmed_max_vwap + 1e-9:
            return False, f"confirmed_vwap_too_high ({vwap:.3f} > {cfg.confirmed_max_vwap:.2f})"
        if net_edge < cfg.confirmed_min_net_edge - 1e-9:
            return False, f"confirmed_edge_too_low ({net_edge:.3f} < {cfg.confirmed_min_net_edge:.2f})"
        return True, "ok"

    if event_type == "STRONG_CATALYST":
        if vwap < cfg.catalyst_min_vwap - 1e-9 or vwap > cfg.catalyst_max_vwap + 1e-9:
            return (
                False,
                f"catalyst_vwap_out_of_range ({vwap:.3f} not in [{cfg.catalyst_min_vwap:.2f}, {cfg.catalyst_max_vwap:.2f}])",
            )
        if net_edge < cfg.catalyst_min_net_edge - 1e-9:
            return False, f"catalyst_edge_too_low ({net_edge:.3f} < {cfg.catalyst_min_net_edge:.2f})"
        return True, "ok"

    return False, f"unsupported_event_type ({event_type})"


def evaluate_news_entry(
    book: Mapping[str, Any] | None,
    *,
    event_type: str,
    adjusted_prob: float,
    current_equity_usd: float,
    cash_usd: float,
    current_total_exposure_usd: float,
    cfg: ExecutionConfig,
) -> TradeEvaluation:
    """Evaluate a verified news trade against live CLOB orderbook & portfolio limits.

    Order of checks:
      1) Spread filter: `best_ask - best_bid <= $0.06` -> else SKIP_SPREAD.
      2) Ask depth within `best_ask + $0.03` >= `$15` -> else SKIP_LIQUIDITY.
      3) Portfolio exposure headroom (`$1,200`) & cash reserve (`$800`) >= `$15` -> else SKIP_LIQUIDITY.
      4) Probe VWAP at `min_position_usd` within `best_ask + $0.03` and check event thresholds -> else SKIP_EDGE.
      5) Auto-size: `min(quarter_kelly, depth_within_3c, portfolio_headroom, cash_headroom)` in `[$15, $60]`.
      6) Re-walk asks strictly within `best_ask + $0.03` for final `size_usd` and re-verify thresholds.
    """
    depth = inspect_book_depth(book, max_ask_slippage_abs=cfg.max_ask_slippage_abs)
    ref_vwap = depth.best_ask
    ref_eff = calc_effective_price(ref_vwap, cfg.taker_fee_rate) if ref_vwap is not None else None
    ref_edge = calc_net_edge(adjusted_prob, ref_eff) if ref_eff is not None else None

    if depth.best_ask is None:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason="empty_asks",
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=None,
            effective_price=None,
            net_edge=None,
            spread=None,
            depth_within_cap_usd=0.0,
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
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=ref_vwap,
            effective_price=ref_eff,
            net_edge=ref_edge,
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    if depth.depth_within_cap_usd + 1e-6 < cfg.min_position_usd:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=f"depth_within_3c_too_low (${depth.depth_within_cap_usd:.2f} < ${cfg.min_position_usd:.2f})",
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=ref_vwap,
            effective_price=ref_eff,
            net_edge=ref_edge,
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    portfolio_headroom = max(0.0, cfg.max_total_exposure_usd - current_total_exposure_usd)
    cash_headroom = max(0.0, cash_usd - cfg.min_cash_reserve_usd)
    max_affordable = min(depth.depth_within_cap_usd, portfolio_headroom, cash_headroom, cfg.max_position_usd)

    if max_affordable + 1e-6 < cfg.min_position_usd:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=(
                f"portfolio_or_cash_limit (max_affordable=${max_affordable:.2f}, "
                f"exposure_headroom=${portfolio_headroom:.2f}, cash_headroom=${cash_headroom:.2f})"
            ),
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=ref_vwap,
            effective_price=ref_eff,
            net_edge=ref_edge,
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=depth.depth_within_cap_usd,
        )

    # Probe VWAP at min_position_usd
    probe = simulate_buy_vwap(
        book,
        size_usd=cfg.min_position_usd,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
    )
    if not probe.ok or probe.vwap is None or probe.effective_price is None:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=f"probe_walk_failed ({probe.reason})",
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=ref_vwap,
            effective_price=ref_eff,
            net_edge=ref_edge,
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=probe.available_usd,
        )

    ok_probe, reason_probe = _check_event_thresholds(
        event_type, adjusted_prob, probe.vwap, probe.effective_price, cfg
    )
    if not ok_probe:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_EDGE",
            reason=reason_probe,
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=calc_net_edge(adjusted_prob, probe.effective_price),
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=probe.available_usd,
        )

    kelly_size = calc_quarter_kelly_size_usd(
        p_side=adjusted_prob,
        effective_price=probe.effective_price,
        current_equity_usd=current_equity_usd,
        kelly_fraction=cfg.kelly_fraction,
        min_position_usd=cfg.min_position_usd,
        max_position_usd=cfg.max_position_usd,
    )
    final_size = round(min(kelly_size, max_affordable), 2)
    if final_size < cfg.min_position_usd:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=f"sized_below_min (${final_size:.2f} < ${cfg.min_position_usd:.2f})",
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=calc_net_edge(adjusted_prob, probe.effective_price),
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=probe.available_usd,
        )

    final_walk = simulate_buy_vwap(
        book,
        size_usd=final_size,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
    )
    if not final_walk.ok or final_walk.vwap is None or final_walk.effective_price is None:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=f"final_walk_failed ({final_walk.reason})",
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=probe.vwap,
            effective_price=probe.effective_price,
            net_edge=calc_net_edge(adjusted_prob, probe.effective_price),
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=final_walk.available_usd,
        )

    ok_final, reason_final = _check_event_thresholds(
        event_type, adjusted_prob, final_walk.vwap, final_walk.effective_price, cfg
    )
    final_edge = calc_net_edge(adjusted_prob, final_walk.effective_price)
    if not ok_final:
        return TradeEvaluation(
            eligible=False,
            action="SKIP_EDGE",
            reason=f"final_{reason_final}",
            event_type=event_type,
            adjusted_prob=adjusted_prob,
            vwap=final_walk.vwap,
            effective_price=final_walk.effective_price,
            net_edge=final_edge,
            spread=depth.spread,
            depth_within_cap_usd=depth.depth_within_cap_usd,
            size_usd=0.0,
            shares=0.0,
            fee_usd=0.0,
            available_usd=final_walk.available_usd,
        )

    return TradeEvaluation(
        eligible=True,
        action="BUY",
        reason="ok",
        event_type=event_type,
        adjusted_prob=adjusted_prob,
        vwap=final_walk.vwap,
        effective_price=final_walk.effective_price,
        net_edge=final_edge,
        spread=depth.spread,
        depth_within_cap_usd=depth.depth_within_cap_usd,
        size_usd=final_walk.size_usd,
        shares=final_walk.shares,
        fee_usd=final_walk.fee_usd,
        available_usd=final_walk.available_usd,
    )


def evaluate_take_profit(
    book: Mapping[str, Any] | None,
    *,
    event_type: str,
    adjusted_prob: float,
    shares: float,
    cost_usd: float,
    cfg: ExecutionConfig,
) -> TakeProfitEvaluation:
    """Smart Take-Profit strictly for STRONG_CATALYST positions.

    Rules:
      - CONFIRMED_RESOLUTION holds until Gamma expiration ($1.00).
      - For STRONG_CATALYST: exit if live `best_bid >= adjusted_prob - 0.03`
        AND net proceeds after walking sorted bids descending and subtracting 1.25% fee
        deliver net profit `>= +20%`.
    """
    if event_type != "STRONG_CATALYST":
        return TakeProfitEvaluation(
            should_exit=False,
            reason="hold_confirmed_resolution_to_expiry",
            best_bid=None,
            sell_vwap=None,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            net_pnl_usd=0.0,
            net_profit_pct=0.0,
        )

    if cost_usd <= 0.0 or shares <= 0.0:
        return TakeProfitEvaluation(
            should_exit=False,
            reason="invalid_position",
            best_bid=None,
            sell_vwap=None,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            net_pnl_usd=0.0,
            net_profit_pct=0.0,
        )

    sell = simulate_sell_bids_vwap(book, shares_to_sell=shares, fee_rate=cfg.taker_fee_rate)
    if sell.best_bid is None:
        return TakeProfitEvaluation(
            should_exit=False,
            reason="empty_bids",
            best_bid=None,
            sell_vwap=None,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            net_pnl_usd=0.0,
            net_profit_pct=0.0,
        )

    target_bid = adjusted_prob - cfg.tp_bid_margin
    if sell.best_bid + 1e-9 < target_bid:
        return TakeProfitEvaluation(
            should_exit=False,
            reason=f"bid_below_target ({sell.best_bid:.3f} < {target_bid:.3f})",
            best_bid=sell.best_bid,
            sell_vwap=sell.sell_vwap,
            gross_proceeds_usd=sell.gross_proceeds_usd,
            fee_usd=sell.fee_usd,
            net_proceeds_usd=sell.net_proceeds_usd,
            net_pnl_usd=(sell.net_proceeds_usd - cost_usd) if sell.ok else 0.0,
            net_profit_pct=((sell.net_proceeds_usd - cost_usd) / cost_usd) if sell.ok else 0.0,
        )

    if not sell.ok or sell.sell_vwap is None:
        return TakeProfitEvaluation(
            should_exit=False,
            reason=f"insufficient_bid_liquidity ({sell.reason})",
            best_bid=sell.best_bid,
            sell_vwap=None,
            gross_proceeds_usd=0.0,
            fee_usd=0.0,
            net_proceeds_usd=0.0,
            net_pnl_usd=0.0,
            net_profit_pct=0.0,
        )

    net_pnl = sell.net_proceeds_usd - cost_usd
    net_profit_pct = net_pnl / cost_usd
    if net_profit_pct + 1e-9 < cfg.tp_min_net_profit_pct:
        return TakeProfitEvaluation(
            should_exit=False,
            reason=f"profit_below_20pct ({net_profit_pct * 100:.1f}% < {cfg.tp_min_net_profit_pct * 100:.0f}%)",
            best_bid=sell.best_bid,
            sell_vwap=sell.sell_vwap,
            gross_proceeds_usd=sell.gross_proceeds_usd,
            fee_usd=sell.fee_usd,
            net_proceeds_usd=sell.net_proceeds_usd,
            net_pnl_usd=net_pnl,
            net_profit_pct=net_profit_pct,
        )

    return TakeProfitEvaluation(
        should_exit=True,
        reason="ok",
        best_bid=sell.best_bid,
        sell_vwap=sell.sell_vwap,
        gross_proceeds_usd=sell.gross_proceeds_usd,
        fee_usd=sell.fee_usd,
        net_proceeds_usd=sell.net_proceeds_usd,
        net_pnl_usd=net_pnl,
        net_profit_pct=net_profit_pct,
    )
