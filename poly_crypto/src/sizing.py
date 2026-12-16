from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from .config import CryptoBotConfig
from .orderbook import inspect_book_depth, simulate_buy_vwap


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


def classify_position_direction(market_type: str, side: str) -> str:
    """Map (market_type, side) to directional crypto delta exposure: BULLISH | BEARISH | NEUTRAL."""
    mtype = str(market_type or "").strip().upper()
    sd = str(side or "").strip().upper()
    if mtype in ("EXPIRY_ABOVE", "ONE_TOUCH_UP"):
        return "BULLISH" if sd == "YES" else "BEARISH"
    if mtype in ("EXPIRY_BELOW", "ONE_TOUCH_DOWN"):
        return "BEARISH" if sd == "YES" else "BULLISH"
    return "NEUTRAL"


@dataclass(frozen=True, slots=True)
class CryptoSizingLimits:
    ok: bool
    min_trade_usd: float
    max_trade_usd: float
    asset_cap_usd: float
    max_total_exposure_usd: float
    max_directional_exposure_usd: float
    reason: str = "ok"


def resolve_crypto_sizing_limits(
    *,
    asset: str,
    current_equity_usd: float,
    cfg: CryptoBotConfig,
) -> CryptoSizingLimits:
    """Resolve dynamic percentage sizing limits (no upper USD cap) or legacy fixed USD limits."""
    eq = max(0.0, float(current_equity_usd))
    max_total_exp = round(eq * float(cfg.max_total_exposure_pct), 2)
    max_dir_exp = round(max_total_exp * float(getattr(cfg, "max_directional_exposure_share", 0.65)), 2)

    if str(getattr(cfg, "sizing_mode", "fixed")).strip().lower() == "percent":
        floor_usd = max(0.0, float(getattr(cfg, "min_order_usd", 5.0)))
        max_floor_pct = float(getattr(cfg, "min_order_max_equity_pct", 0.05))
        if eq <= 0.0:
            return CryptoSizingLimits(False, 0.0, 0.0, 0.0, 0.0, 0.0, "non_positive_effective_equity")
        if floor_usd > 0.0 and max_floor_pct > 0.0 and floor_usd > max_floor_pct * eq + 1e-9:
            return CryptoSizingLimits(
                ok=False,
                min_trade_usd=0.0,
                max_trade_usd=0.0,
                asset_cap_usd=cfg.asset_cap_usd(asset, eq),
                max_total_exposure_usd=max_total_exp,
                max_directional_exposure_usd=max_dir_exp,
                reason=(
                    f"min_order_exceeds_{max_floor_pct*100:.0f}pct_equity "
                    f"(${floor_usd:.2f} > ${max_floor_pct*eq:.2f} at eq=${eq:.2f})"
                ),
            )
        min_trade = max(floor_usd, eq * max(0.0, float(cfg.min_position_pct)))
        max_trade = max(min_trade, eq * max(0.0, float(cfg.max_position_pct)))
        hard_cap = getattr(cfg, "hard_max_order_usd", None)
        if hard_cap is not None and float(hard_cap) > 0.0:
            max_trade = min(max_trade, float(hard_cap))
            min_trade = min(min_trade, max_trade)
        return CryptoSizingLimits(
            ok=True,
            min_trade_usd=round(min_trade, 2),
            max_trade_usd=round(max_trade, 2),
            asset_cap_usd=cfg.asset_cap_usd(asset, eq),
            max_total_exposure_usd=max_total_exp,
            max_directional_exposure_usd=max_dir_exp,
            reason="ok",
        )

    return CryptoSizingLimits(
        ok=True,
        min_trade_usd=float(cfg.min_trade_usd),
        max_trade_usd=float(cfg.max_trade_usd),
        asset_cap_usd=cfg.asset_cap_usd(asset, eq),
        max_total_exposure_usd=max_total_exp,
        max_directional_exposure_usd=max_dir_exp,
        reason="ok",
    )


@dataclass(slots=True)
class SideEvaluation:
    eligible: bool
    action: str  # "BUY" | "SKIP_SPREAD" | "SKIP_LIQUIDITY" | "SKIP_FILTER" | "SKIP_EDGE" | "SKIP_SUSPECT_EDGE" | "SKIP_ASSET_CAP" | "SKIP_DIRECTION_CAP" | "SKIP_EXPOSURE"
    reason: str
    side: str
    p_side: float
    best_bid: float | None = None
    best_ask: float | None = None
    spread: float | None = None
    depth_usd: float = 0.0
    vwap: float | None = None
    effective_price: float | None = None
    net_edge: float | None = None
    kelly_raw_usd: float = 0.0
    size_usd: float = 0.0
    trade_usd: float = 0.0
    fee_usd: float = 0.0
    shares: float = 0.0
    levels_used: int = 0
    direction: str = "NEUTRAL"


def compute_binary_kelly_size(
    *,
    p_win: float,
    effective_price: float,
    equity_usd: float,
    kelly_fraction: float,
) -> float:
    """Fractional Kelly size for a binary option paying $1.00 on win with total cost `effective_price`."""
    if equity_usd <= 0.0 or effective_price <= 0.0 or effective_price >= 1.0:
        return 0.0
    edge = p_win - effective_price
    if edge <= 0.0:
        return 0.0
    f_star = edge / (1.0 - effective_price)
    return max(0.0, equity_usd * kelly_fraction * f_star)


def evaluate_side_entry(
    *,
    side: str,
    asset: str,
    book: Mapping[str, Any] | None,
    p_side: float,
    current_equity_usd: float,
    cash_usd: float,
    current_asset_exposure_usd: float,
    current_total_exposure_usd: float,
    cfg: CryptoBotConfig,
    market_type: str = "",
    current_direction_exposure_usd: float = 0.0,
    current_open_positions_count: int = 0,
) -> SideEvaluation:
    """Run orderbook, edge, Kelly % sizing, directional delta cap, and anti-correlation risk checks."""
    direction = classify_position_direction(market_type, side) if market_type else "NEUTRAL"
    limits = resolve_crypto_sizing_limits(
        asset=asset,
        current_equity_usd=current_equity_usd,
        cfg=cfg,
    )
    depth = inspect_book_depth(book, max_ask_slippage_abs=cfg.max_ask_slippage_abs)

    if not limits.ok:
        return SideEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=limits.reason,
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            direction=direction,
        )

    if depth.best_ask is None:
        return SideEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason="empty_asks",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=None,
            spread=None,
            depth_usd=0.0,
            direction=direction,
        )

    # 1. Spread check
    if depth.spread is None or depth.spread > cfg.max_spread + 1e-9:
        spr_str = f"{depth.spread:.3f}" if depth.spread is not None else "no_bid"
        return SideEvaluation(
            eligible=False,
            action="SKIP_SPREAD",
            reason=f"spread={spr_str} > max={cfg.max_spread:.3f}",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            direction=direction,
        )

    # 2. Book depth check
    if depth.depth_within_cap_usd + 1e-6 < cfg.min_book_liquidity_usd:
        return SideEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=f"depth=${depth.depth_within_cap_usd:.1f} < min=${cfg.min_book_liquidity_usd:.0f}",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            direction=direction,
        )

    # 3. Quick entry-price band check on best_ask before walking
    if depth.best_ask < cfg.min_entry_price - 1e-9 or depth.best_ask > cfg.max_entry_price + 1e-9:
        return SideEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"best_ask={depth.best_ask:.3f} outside [{cfg.min_entry_price:.2f}, {cfg.max_entry_price:.2f}]",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            direction=direction,
        )

    # 4. Probe VWAP at reference stake (min_trade_usd..max_trade_usd) to compute initial edge & Kelly size
    probe_size = min(limits.max_trade_usd, max(limits.min_trade_usd, 25.0))
    if depth.depth_within_cap_usd > 0.0:
        probe_size = min(probe_size, max(limits.min_trade_usd, depth.depth_within_cap_usd))
    probe_walk = simulate_buy_vwap(
        book=book,
        size_usd=probe_size,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
        fee_schedule_rate=cfg.fee_schedule_rate,
        fee_schedule_exponent=cfg.fee_schedule_exponent,
    )
    if not probe_walk.ok or probe_walk.vwap is None or probe_walk.effective_price is None:
        return SideEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=probe_walk.reason,
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            direction=direction,
        )

    probe_edge = p_side - probe_walk.effective_price
    if probe_walk.vwap < cfg.min_entry_price - 1e-9 or probe_walk.vwap > cfg.max_entry_price + 1e-9:
        return SideEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"vwap={probe_walk.vwap:.3f} outside [{cfg.min_entry_price:.2f}, {cfg.max_entry_price:.2f}]",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=probe_walk.vwap,
            effective_price=probe_walk.effective_price,
            net_edge=probe_edge,
            direction=direction,
        )

    if probe_edge < cfg.min_edge - 1e-9:
        return SideEvaluation(
            eligible=False,
            action="SKIP_EDGE",
            reason=f"edge={probe_edge*100:+.2f}% < min={cfg.min_edge*100:.1f}%",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=probe_walk.vwap,
            effective_price=probe_walk.effective_price,
            net_edge=probe_edge,
            direction=direction,
        )

    if probe_edge > cfg.max_suspect_edge + 1e-9:
        return SideEvaluation(
            eligible=False,
            action="SKIP_SUSPECT_EDGE",
            reason=f"edge={probe_edge*100:+.2f}% > suspect_cap={cfg.max_suspect_edge*100:.1f}%",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=probe_walk.vwap,
            effective_price=probe_walk.effective_price,
            net_edge=probe_edge,
            direction=direction,
        )

    # 5. Anti-correlation asset cap, directional delta cap (<=65% across BTC+ETH+SOL), & total exposure cap
    asset_cap = limits.asset_cap_usd
    asset_room = max(0.0, asset_cap - current_asset_exposure_usd)
    if asset_room + 1e-6 < limits.min_trade_usd:
        return SideEvaluation(
            eligible=False,
            action="SKIP_ASSET_CAP",
            reason=f"{asset}_exposure=${current_asset_exposure_usd:.2f}/${asset_cap:.0f}",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=probe_walk.vwap,
            effective_price=probe_walk.effective_price,
            net_edge=probe_edge,
            direction=direction,
        )

    dir_room = float("inf")
    dir_share = float(getattr(cfg, "max_directional_exposure_share", 0.65))
    dir_min_pos = int(getattr(cfg, "directional_cap_min_positions", 3))
    if direction in ("BULLISH", "BEARISH") and limits.max_directional_exposure_usd > 0.0:
        abs_dir_room = max(0.0, limits.max_directional_exposure_usd - float(current_direction_exposure_usd))
        dir_room = abs_dir_room

        # Dynamic directional cap against ACTUAL current + new open exposure once >= dir_min_pos positions are open:
        # require (D + s) / (T + s) <= dir_share  ==>  s <= (dir_share * T - D) / (1 - dir_share).
        dynamic_active = (
            0.0 < dir_share < 1.0
            and int(current_open_positions_count) >= max(0, dir_min_pos)
            and float(current_total_exposure_usd) > 0.0
        )
        dynamic_dir_room = float("inf")
        if dynamic_active:
            raw_dyn = (dir_share * float(current_total_exposure_usd) - float(current_direction_exposure_usd)) / (
                1.0 - dir_share
            )
            dynamic_dir_room = max(0.0, math.floor(raw_dyn * 100.0) / 100.0)
            dir_room = min(dir_room, dynamic_dir_room)

        if dir_room + 1e-6 < limits.min_trade_usd:
            if dynamic_active and dynamic_dir_room <= abs_dir_room:
                proj_total = float(current_total_exposure_usd) + limits.min_trade_usd
                proj_dir = float(current_direction_exposure_usd) + limits.min_trade_usd
                proj_share = (proj_dir / proj_total * 100.0) if proj_total > 0.0 else 100.0
                reason = (
                    f"{direction}_share={proj_share:.1f}% > {dir_share*100:.0f}% "
                    f"(dir=${current_direction_exposure_usd:.2f}/open=${current_total_exposure_usd:.2f}, "
                    f"open_pos={int(current_open_positions_count)} >= {dir_min_pos})"
                )
            else:
                reason = (
                    f"{direction}_exposure=${current_direction_exposure_usd:.2f}/"
                    f"${limits.max_directional_exposure_usd:.0f} "
                    f"({dir_share*100:.0f}% of max_exp)"
                )
            return SideEvaluation(
                eligible=False,
                action="SKIP_DIRECTION_CAP",
                reason=reason,
                side=side,
                p_side=p_side,
                best_bid=depth.best_bid,
                best_ask=depth.best_ask,
                spread=depth.spread,
                depth_usd=depth.depth_within_cap_usd,
                vwap=probe_walk.vwap,
                effective_price=probe_walk.effective_price,
                net_edge=probe_edge,
                direction=direction,
            )

    max_total_exp_usd = limits.max_total_exposure_usd
    total_room = max(0.0, max_total_exp_usd - current_total_exposure_usd)
    if total_room + 1e-6 < limits.min_trade_usd or cash_usd + 1e-6 < limits.min_trade_usd:
        return SideEvaluation(
            eligible=False,
            action="SKIP_EXPOSURE",
            reason=f"total_exp=${current_total_exposure_usd:.2f}/${max_total_exp_usd:.0f} cash=${cash_usd:.2f}",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=probe_walk.vwap,
            effective_price=probe_walk.effective_price,
            net_edge=probe_edge,
            direction=direction,
        )

    # 6. Fractional Kelly sizing clamped to dynamic max_trade_usd (no upper USD cap in percent mode),
    #    asset room, directional delta room, total room, cash, and book depth within slippage cap.
    kelly_raw = compute_binary_kelly_size(
        p_win=p_side,
        effective_price=probe_walk.effective_price,
        equity_usd=current_equity_usd,
        kelly_fraction=cfg.kelly_fraction,
    )
    depth_capped_usd = int(depth.depth_within_cap_usd * 100.0) / 100.0
    target_size = min(
        kelly_raw,
        limits.max_trade_usd,
        asset_room,
        dir_room,
        total_room,
        cash_usd,
        depth_capped_usd,
    )
    target_size = round(target_size, 2)
    if target_size < limits.min_trade_usd:
        return SideEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"kelly_size=${target_size:.2f} < min_trade=${limits.min_trade_usd:.2f}",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=probe_walk.vwap,
            effective_price=probe_walk.effective_price,
            net_edge=probe_edge,
            kelly_raw_usd=kelly_raw,
            direction=direction,
        )

    # 7. Exact VWAP walk at final target_size
    final_walk = simulate_buy_vwap(
        book=book,
        size_usd=target_size,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
        fee_schedule_rate=cfg.fee_schedule_rate,
        fee_schedule_exponent=cfg.fee_schedule_exponent,
    )
    if not final_walk.ok or final_walk.vwap is None or final_walk.effective_price is None:
        return SideEvaluation(
            eligible=False,
            action="SKIP_LIQUIDITY",
            reason=final_walk.reason,
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            kelly_raw_usd=kelly_raw,
            direction=direction,
        )

    final_edge = p_side - final_walk.effective_price
    if final_walk.vwap < cfg.min_entry_price - 1e-9 or final_walk.vwap > cfg.max_entry_price + 1e-9:
        return SideEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"final_vwap={final_walk.vwap:.3f} outside [{cfg.min_entry_price:.2f}, {cfg.max_entry_price:.2f}]",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=final_walk.vwap,
            effective_price=final_walk.effective_price,
            net_edge=final_edge,
            kelly_raw_usd=kelly_raw,
            direction=direction,
        )

    if final_edge < cfg.min_edge - 1e-9:
        return SideEvaluation(
            eligible=False,
            action="SKIP_EDGE",
            reason=f"final_edge={final_edge*100:+.2f}% < min={cfg.min_edge*100:.1f}%",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=final_walk.vwap,
            effective_price=final_walk.effective_price,
            net_edge=final_edge,
            kelly_raw_usd=kelly_raw,
            direction=direction,
        )

    if final_edge > cfg.max_suspect_edge + 1e-9:
        return SideEvaluation(
            eligible=False,
            action="SKIP_SUSPECT_EDGE",
            reason=f"final_edge={final_edge*100:+.2f}% > suspect_cap={cfg.max_suspect_edge*100:.1f}%",
            side=side,
            p_side=p_side,
            best_bid=depth.best_bid,
            best_ask=depth.best_ask,
            spread=depth.spread,
            depth_usd=depth.depth_within_cap_usd,
            vwap=final_walk.vwap,
            effective_price=final_walk.effective_price,
            net_edge=final_edge,
            kelly_raw_usd=kelly_raw,
            direction=direction,
        )

    return SideEvaluation(
        eligible=True,
        action="BUY",
        reason="ok",
        side=side,
        p_side=p_side,
        best_bid=depth.best_bid,
        best_ask=depth.best_ask,
        spread=depth.spread,
        depth_usd=depth.depth_within_cap_usd,
        vwap=final_walk.vwap,
        effective_price=final_walk.effective_price,
        net_edge=final_edge,
        kelly_raw_usd=kelly_raw,
        size_usd=final_walk.size_usd,
        trade_usd=final_walk.trade_usd,
        fee_usd=final_walk.fee_usd,
        shares=final_walk.shares,
        levels_used=final_walk.levels_used,
        direction=direction,
    )


def pick_best_side(yes_eval: SideEvaluation, no_eval: SideEvaluation) -> SideEvaluation:
    """Pick the best side between YES and NO: prefer eligible with highest net_edge."""
    if yes_eval.eligible and no_eval.eligible:
        return yes_eval if (yes_eval.net_edge or -9.0) >= (no_eval.net_edge or -9.0) else no_eval
    if yes_eval.eligible:
        return yes_eval
    if no_eval.eligible:
        return no_eval

    # Neither eligible: return the side with higher (or available) net_edge, or prefer non-SKIP_FILTER informative skip
    e_yes = yes_eval.net_edge if yes_eval.net_edge is not None else -99.0
    e_no = no_eval.net_edge if no_eval.net_edge is not None else -99.0
    if e_yes != e_no:
        return yes_eval if e_yes > e_no else no_eval
    priority = {
        "SKIP_DIRECTION_CAP": 6,
        "SKIP_ASSET_CAP": 5,
        "SKIP_SUSPECT_EDGE": 4,
        "SKIP_SPREAD": 3,
        "SKIP_LIQUIDITY": 2,
        "SKIP_EDGE": 1,
        "SKIP_EXPOSURE": 1,
        "SKIP_FILTER": 0,
    }
    return yes_eval if priority.get(yes_eval.action, 0) >= priority.get(no_eval.action, 0) else no_eval
