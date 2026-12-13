"""Fractional Kelly position sizing and bankroll exposure guardrails."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SizingDecision:
    ok: bool
    stake_usd: float = 0.0
    full_kelly_f: float = 0.0
    reason: str = ""


def compute_kelly_stake(
    fair_prob: float,
    effective_price: float,
    cash_usd: float,
    current_open_cost_usd: float,
    equity_usd: float,
    kelly_fraction: float = 0.25,
    min_trade_usd: float = 10.0,
    max_trade_usd: float = 45.0,
    max_total_exposure_pct: float = 0.50,
) -> SizingDecision:
    if effective_price <= 0.0 or effective_price >= 1.0:
        return SizingDecision(ok=False, reason="SKIP_FILTER")
    edge = fair_prob - effective_price
    if edge <= 0.0:
        return SizingDecision(ok=False, reason="SKIP_EDGE")

    # Binary option Kelly fraction: f* = (p - c) / (1 - c)
    full_kelly = edge / (1.0 - effective_price)
    raw_stake = equity_usd * full_kelly * kelly_fraction

    max_total_open_usd = equity_usd * max_total_exposure_pct
    remaining_exposure = max(0.0, max_total_open_usd - current_open_cost_usd)
    if remaining_exposure < min_trade_usd:
        return SizingDecision(ok=False, full_kelly_f=full_kelly, reason="SKIP_EXPOSURE_CAP")

    capped = min(raw_stake, max_trade_usd, remaining_exposure, cash_usd)
    if capped < min_trade_usd:
        return SizingDecision(ok=False, full_kelly_f=full_kelly, reason="SKIP_MIN_STAKE")

    return SizingDecision(
        ok=True,
        stake_usd=round(capped, 2),
        full_kelly_f=full_kelly,
        reason="ok",
    )
