"""Power Devigging engine for 2-way and 3-way sharp bookmaker lines."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True, slots=True)
class DevigResult:
    ok: bool
    fair_probs: tuple[float, ...] = ()
    raw_implied: tuple[float, ...] = ()
    overround: float = 0.0
    power_k: float = 1.0
    reason: str = ""


def american_to_decimal(american_odds: int | float) -> float:
    """Convert US/American odds (e.g. -145, +125) to European decimal odds."""
    val = float(american_odds)
    if not math.isfinite(val) or abs(val) < 100.0:
        raise ValueError(f"invalid_american_odds:{american_odds}")
    if val > 0:
        return 1.0 + (val / 100.0)
    return 1.0 + (100.0 / abs(val))


def devig_power(
    decimal_odds: Sequence[float],
    max_overround: float = 1.07,
) -> DevigResult:
    """Remove bookmaker vig using the Power Method: find k > 0 such that sum((1/o_i)^k) = 1.

    Power devig accounts cleanly for favourite-longshot bias on both 2-way (NBA/NHL/Tennis/UFC/CS2)
    and 3-way (Soccer 1X2) markets, and guarantees exact sum(fair_probs) == 1.0000.
    Lines with overround > max_overround are rejected with reason='SKIP_HIGH_VIG'.
    """
    if len(decimal_odds) < 2:
        return DevigResult(ok=False, reason="INVALID_OUTCOME_COUNT")

    raw_probs: list[float] = []
    for o in decimal_odds:
        val = float(o)
        if not math.isfinite(val) or val <= 1.0001:
            return DevigResult(ok=False, reason="INVALID_ODDS")
        raw_probs.append(1.0 / val)

    overround = sum(raw_probs)
    if overround < 0.985:
        return DevigResult(
            ok=False,
            raw_implied=tuple(raw_probs),
            overround=overround,
            reason="INVALID_UNDERROUND",
        )
    if overround > max_overround + 1e-9:
        return DevigResult(
            ok=False,
            raw_implied=tuple(raw_probs),
            overround=overround,
            reason="SKIP_HIGH_VIG",
        )

    # Zero-vig or slight underround (e.g., Betfair exchange): normalize directly
    if abs(overround - 1.0) <= 1e-9:
        fair = tuple(raw_probs)
        return DevigResult(
            ok=True,
            fair_probs=fair,
            raw_implied=tuple(raw_probs),
            overround=overround,
            power_k=1.0,
            reason="ok",
        )

    def _f(k: float) -> float:
        return sum(p**k for p in raw_probs) - 1.0

    # If overround > 1, f(1) > 0 and f(k) strictly decreases with k > 0 -> root k > 1
    # If overround < 1, f(1) < 0 -> root k in (0, 1)
    if overround > 1.0:
        lo, hi = 1.0, 2.0
        while _f(hi) > 0.0 and hi < 64.0:
            hi *= 2.0
    else:
        lo, hi = 0.05, 1.0
        while _f(lo) < 0.0 and lo > 1e-4:
            lo *= 0.5

    for _ in range(100):
        mid = 0.5 * (lo + hi)
        val = _f(mid)
        if abs(val) < 1e-13:
            lo = hi = mid
            break
        if val > 0.0:
            lo = mid
        else:
            hi = mid

    k = 0.5 * (lo + hi)
    powered = [p**k for p in raw_probs]
    total = sum(powered)
    if total <= 0.0 or not math.isfinite(total):
        return DevigResult(ok=False, raw_implied=tuple(raw_probs), overround=overround, reason="DEVIG_CONVERGENCE_ERROR")

    fair = tuple(p / total for p in powered)
    return DevigResult(
        ok=True,
        fair_probs=fair,
        raw_implied=tuple(raw_probs),
        overround=overround,
        power_k=k,
        reason="ok",
    )


def devig_matchbook_mid(
    back_odds: Sequence[float],
    lay_odds: Sequence[float | None],
    max_overround: float = 1.07,
) -> DevigResult:
    """Devig Matchbook exchange markets using mid(back, lay) in probability space + multiplicative normalization.

    For each outcome i with valid back b_i and lay l_i (>= b_i):
      p_mid_i = 0.5 * (1 / b_i + 1 / l_i)
    (falls back to 1 / b_i only if l_i is None).
    Then fair_i = p_mid_i / sum(p_mid), guaranteeing exact sum(fair_probs) == 1.0 without single-side back bias.
    """
    if len(back_odds) < 2 or len(back_odds) != len(lay_odds):
        return DevigResult(ok=False, reason="INVALID_OUTCOME_COUNT")

    mid_probs: list[float] = []
    for b_raw, l_raw in zip(back_odds, lay_odds):
        b = float(b_raw)
        if not math.isfinite(b) or b <= 1.0001:
            return DevigResult(ok=False, reason="INVALID_ODDS")
        p_back = 1.0 / b
        if l_raw is not None:
            l = float(l_raw)
            if not math.isfinite(l) or l <= 1.0001 or l < b - 1e-6:
                return DevigResult(ok=False, reason="INVALID_ODDS")
            p_lay = 1.0 / l
            mid_probs.append(0.5 * (p_back + p_lay))
        else:
            mid_probs.append(p_back)

    total = sum(mid_probs)
    if total < 0.95:
        return DevigResult(
            ok=False,
            raw_implied=tuple(mid_probs),
            overround=total,
            reason="INVALID_UNDERROUND",
        )
    if total > max_overround + 1e-9:
        return DevigResult(
            ok=False,
            raw_implied=tuple(mid_probs),
            overround=total,
            reason="SKIP_HIGH_VIG",
        )

    fair = tuple(p / total for p in mid_probs)
    return DevigResult(
        ok=True,
        fair_probs=fair,
        raw_implied=tuple(mid_probs),
        overround=total,
        power_k=1.0,
        reason="ok",
    )
