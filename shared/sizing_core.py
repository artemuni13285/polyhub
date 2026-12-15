"""Unified Auto-Compounding dynamic percentage sizing helpers (no upper USD cap).

Shared by Copytrader, Weather v2, Crypto-Options, and Live CLOB guardrails.
Capital base:
    effective_equity = min(realized_equity, mtm_equity)
where:
    realized_equity = cash_usd + open_cost_basis
    mtm_equity      = cash_usd + open_mtm_value
"""

from __future__ import annotations

import math
from dataclasses import dataclass

DEFAULT_MIN_ORDER_USD = 5.0
DEFAULT_MIN_ORDER_MAX_EQUITY_PCT = 0.05


@dataclass(frozen=True, slots=True)
class PercentOrderResult:
    ok: bool
    order_usd: float
    effective_equity_usd: float
    stake_pct: float
    reason: str = "ok"


@dataclass(frozen=True, slots=True)
class PercentCorridorResult:
    ok: bool
    min_position_usd: float
    max_position_usd: float
    effective_equity_usd: float
    reason: str = "ok"


def compute_effective_equity(
    cash_usd: float,
    open_cost_usd: float,
    open_mtm_value_usd: float | None = None,
) -> float:
    """Compute conservative compounding equity: min(realized_equity, mtm_equity).

    - When open positions are in drawdown, MTM drops immediately -> smaller risk.
    - When open positions spike temporarily on thin books, realized_equity caps stake -> no over-sizing.
    - When profits are realized, both realized_equity and mtm_equity rise -> smooth auto-compounding.
    """
    realized = max(0.0, float(cash_usd) + float(open_cost_usd))
    if open_mtm_value_usd is None or not math.isfinite(float(open_mtm_value_usd)):
        return realized
    mtm = max(0.0, float(cash_usd) + float(open_mtm_value_usd))
    return min(realized, mtm)


def compute_mtm_drawdown_pct(
    *,
    peak_equity_usd: float,
    realized_equity_usd: float,
    mtm_equity_usd: float,
    initial_balance_usd: float = 0.0,
) -> float:
    """Compute floating MTM drawdown percentage in [0.0, 100.0] against peak equity."""
    peak_ref = max(float(peak_equity_usd), float(realized_equity_usd), float(initial_balance_usd))
    if peak_ref <= 0.0:
        return 0.0
    dd = max(0.0, peak_ref - float(mtm_equity_usd))
    return (dd / peak_ref) * 100.0


def resolve_percent_order_usd(
    *,
    effective_equity_usd: float,
    target_pct: float,
    min_order_usd: float = DEFAULT_MIN_ORDER_USD,
    min_order_max_equity_pct: float = DEFAULT_MIN_ORDER_MAX_EQUITY_PCT,
    hard_max_order_usd: float | None = None,
) -> PercentOrderResult:
    """Compute dynamic percentage stake with CLOB min floor and NO default upper USD cap.

    Skips entry if `min_order_usd > min_order_max_equity_pct * effective_equity_usd`
    (e.g., `$5.00 > 5% * effective_equity` when equity < `$100`).
    """
    eq = float(effective_equity_usd)
    pct = max(0.0, float(target_pct))
    floor_usd = max(0.0, float(min_order_usd))

    if not math.isfinite(eq) or eq <= 0.0:
        return PercentOrderResult(False, 0.0, max(0.0, eq), 0.0, "non_positive_effective_equity")

    if floor_usd > 0.0 and min_order_max_equity_pct > 0.0:
        max_allowed_floor = min_order_max_equity_pct * eq
        if floor_usd > max_allowed_floor + 1e-9:
            return PercentOrderResult(
                ok=False,
                order_usd=0.0,
                effective_equity_usd=eq,
                stake_pct=0.0,
                reason=(
                    f"min_order_exceeds_{min_order_max_equity_pct*100:.0f}pct_equity "
                    f"(${floor_usd:.2f} > ${max_allowed_floor:.2f} at eq=${eq:.2f})"
                ),
            )

    raw_usd = eq * pct
    order_usd = max(floor_usd, raw_usd)
    if hard_max_order_usd is not None and float(hard_max_order_usd) > 0.0:
        order_usd = min(order_usd, float(hard_max_order_usd))

    order_usd = round(order_usd, 2)
    if order_usd <= 0.0:
        return PercentOrderResult(False, 0.0, eq, 0.0, "zero_order_size")

    return PercentOrderResult(
        ok=True,
        order_usd=order_usd,
        effective_equity_usd=eq,
        stake_pct=order_usd / eq,
        reason="ok",
    )


def resolve_percent_corridor_usd(
    *,
    effective_equity_usd: float,
    min_position_pct: float,
    max_position_pct: float,
    min_order_usd: float = DEFAULT_MIN_ORDER_USD,
    min_order_max_equity_pct: float = DEFAULT_MIN_ORDER_MAX_EQUITY_PCT,
    hard_max_order_usd: float | None = None,
) -> PercentCorridorResult:
    """Compute dynamic [min_position_usd, max_position_usd] corridor strictly in % of effective_equity."""
    eq = float(effective_equity_usd)
    floor_usd = max(0.0, float(min_order_usd))

    if not math.isfinite(eq) or eq <= 0.0:
        return PercentCorridorResult(False, 0.0, 0.0, max(0.0, eq), "non_positive_effective_equity")

    if floor_usd > 0.0 and min_order_max_equity_pct > 0.0:
        max_allowed_floor = min_order_max_equity_pct * eq
        if floor_usd > max_allowed_floor + 1e-9:
            return PercentCorridorResult(
                ok=False,
                min_position_usd=0.0,
                max_position_usd=0.0,
                effective_equity_usd=eq,
                reason=(
                    f"min_order_exceeds_{min_order_max_equity_pct*100:.0f}pct_equity "
                    f"(${floor_usd:.2f} > ${max_allowed_floor:.2f} at eq=${eq:.2f})"
                ),
            )

    min_usd = max(floor_usd, eq * max(0.0, float(min_position_pct)))
    max_usd = max(min_usd, eq * max(0.0, float(max_position_pct)))
    if hard_max_order_usd is not None and float(hard_max_order_usd) > 0.0:
        cap = float(hard_max_order_usd)
        max_usd = min(max_usd, cap)
        min_usd = min(min_usd, max_usd)

    return PercentCorridorResult(
        ok=True,
        min_position_usd=round(min_usd, 2),
        max_position_usd=round(max_usd, 2),
        effective_equity_usd=eq,
        reason="ok",
    )
