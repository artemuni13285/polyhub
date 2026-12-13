from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .config import CryptoBotConfig
from .orderbook import inspect_book_depth, simulate_buy_vwap


@dataclass(slots=True)
class SideEvaluation:
    eligible: bool
    action: str  # "BUY" | "SKIP_SPREAD" | "SKIP_LIQUIDITY" | "SKIP_FILTER" | "SKIP_EDGE" | "SKIP_SUSPECT_EDGE" | "SKIP_ASSET_CAP" | "SKIP_EXPOSURE"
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
) -> SideEvaluation:
    """Run all orderbook, edge, Kelly sizing, and anti-correlation risk checks for one side."""
    depth = inspect_book_depth(book, max_ask_slippage_abs=cfg.max_ask_slippage_abs)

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
        )

    # 4. Probe VWAP at reference stake (min_trade_usd..max_trade_usd) to compute initial edge & Kelly size
    probe_size = min(cfg.max_trade_usd, max(cfg.min_trade_usd, 25.0))
    probe_walk = simulate_buy_vwap(
        book=book,
        size_usd=probe_size,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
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
        )

    # 5. Anti-correlation asset cap & total exposure cap
    asset_cap = cfg.asset_cap_usd(asset)
    asset_room = max(0.0, asset_cap - current_asset_exposure_usd)
    if asset_room + 1e-6 < cfg.min_trade_usd:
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
        )

    max_total_exp_usd = max(0.0, current_equity_usd * cfg.max_total_exposure_pct)
    total_room = max(0.0, max_total_exp_usd - current_total_exposure_usd)
    if total_room + 1e-6 < cfg.min_trade_usd or cash_usd + 1e-6 < cfg.min_trade_usd:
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
        )

    # 6. Fractional Kelly sizing clamped to max_trade_usd, asset room, total room, and cash
    kelly_raw = compute_binary_kelly_size(
        p_win=p_side,
        effective_price=probe_walk.effective_price,
        equity_usd=current_equity_usd,
        kelly_fraction=cfg.kelly_fraction,
    )
    target_size = min(kelly_raw, cfg.max_trade_usd, asset_room, total_room, cash_usd)
    target_size = round(target_size, 2)
    if target_size < cfg.min_trade_usd:
        return SideEvaluation(
            eligible=False,
            action="SKIP_FILTER",
            reason=f"kelly_size=${target_size:.2f} < min_trade=${cfg.min_trade_usd:.2f}",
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
        )

    # 7. Exact VWAP walk at final target_size
    final_walk = simulate_buy_vwap(
        book=book,
        size_usd=target_size,
        fee_rate=cfg.taker_fee_rate,
        max_ask_slippage_abs=cfg.max_ask_slippage_abs,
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
        "SKIP_ASSET_CAP": 5,
        "SKIP_SUSPECT_EDGE": 4,
        "SKIP_SPREAD": 3,
        "SKIP_LIQUIDITY": 2,
        "SKIP_EDGE": 1,
        "SKIP_EXPOSURE": 1,
        "SKIP_FILTER": 0,
    }
    return yes_eval if priority.get(yes_eval.action, 0) >= priority.get(no_eval.action, 0) else no_eval
