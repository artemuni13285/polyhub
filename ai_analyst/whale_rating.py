"""Smart Whale Scoring & Tier Classification Engine for PolyHub (strictly backend Python).

Evaluates tracked copy-trading wallets on a 0..100 scale using:
- Bayesian-smoothed win rate (prior 50% with weight m=6) so 1W/0L never outranks 7W/3L;
- Sample confidence weight based on UNIQUE closed markets (`min(1.0, closed_markets / 10.0)`);
- Realized ROI % on closed turnover (tanh-damped & sample-weighted);
- Realized PnL $ + log-smoothed closed turnover scale;
- Execution quality adjustment (penalty for avg slippage > 1.0% or high SKIP_SLIPPAGE share,
  modest bonus for <= 0% slippage on real sample).
"""

from __future__ import annotations

import math
from typing import Any

BAYES_PRIOR_WINS = 3.0
BAYES_PRIOR_TOTAL = 6.0  # m = 6 -> 50% neutral prior
SAMPLE_FULL_MARKETS = 10.0
BASE_SCORE = 45.0

TIER_LABELS_RU: dict[str, str] = {
    "top": "Топ / Готов к Live",
    "low_sample": "Малая выборка",
    "unstable": "Нестабильный / Slippage",
    "weak": "Слабый / Отключить",
}


def _sf(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _si(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def compute_whale_rating(
    *,
    closed_markets: int,
    buys: int,
    wins: int,
    losses: int,
    closed_turnover_usd: float,
    realized_pnl_usd: float,
    avg_buy_slippage_pct: float | None,
    skip_slippage: int,
) -> dict[str, Any]:
    """Compute deterministic Whale Score (0..100), tier badge, and transparent point breakdown."""
    cm = max(0, int(closed_markets))
    buys_n = max(0, int(buys))
    w_n = max(0, int(wins))
    l_n = max(0, int(losses))
    decided = w_n + l_n
    turnover = max(0.0, float(closed_turnover_usd))
    r_pnl = float(realized_pnl_usd)
    skip_n = max(0, int(skip_slippage))

    # 1. Sample confidence weight strictly on unique closed markets
    sample_weight = min(1.0, cm / SAMPLE_FULL_MARKETS)

    # 2. Bayesian-smoothed win rate (prior 50%, m = 6)
    raw_wr = (w_n / decided) if decided > 0 else 0.0
    adj_wr = (w_n + BAYES_PRIOR_WINS) / (decided + BAYES_PRIOR_TOTAL)
    wr_pts = max(-15.0, min(20.0, (adj_wr - 0.50) * 65.0 * (0.25 + 0.75 * sample_weight)))

    # 3. Realized ROI on closed turnover (smooth tanh compression + sample weight)
    roi_pct: float | None = (r_pnl / turnover * 100.0) if turnover > 0.004 else None
    roi_for_math = roi_pct if roi_pct is not None else 0.0
    roi_pts = 22.0 * math.tanh(roi_for_math / 35.0) * (0.10 + 0.90 * sample_weight)

    # 4. Realized PnL + log-smoothed closed turnover scale
    turnover_factor = (
        min(1.0, math.log1p(turnover / 80.0) / math.log1p(10.0)) if turnover > 0.0 else 0.0
    )
    pnl_norm = math.tanh(r_pnl / 150.0)
    if r_pnl >= 0.0:
        pnl_turnover_pts = (12.0 * pnl_norm * (0.10 + 0.90 * sample_weight)) + (
            7.0 * turnover_factor * sample_weight
        )
    else:
        pnl_turnover_pts = 16.0 * pnl_norm * (0.20 + 0.80 * sample_weight)

    # 5. Execution quality / slippage adjustment
    slip_pts = 0.0
    if avg_buy_slippage_pct is not None and buys_n > 0:
        slip_val = float(avg_buy_slippage_pct)
        if slip_val <= 0.0:
            # Small bonus for zero/negative slippage, scaled by real closed-market sample
            slip_pts += min(4.0, (abs(slip_val) * 2.0 + 1.0)) * min(1.0, cm / 5.0)
        elif slip_val > 1.0:
            slip_pts -= min(12.0, (slip_val - 1.0) * 4.0)

    total_signals = buys_n + skip_n
    skip_share = (skip_n / total_signals) if total_signals > 0 else 0.0
    if skip_share > 0.15 and total_signals >= 2:
        slip_pts -= min(10.0, (skip_share - 0.15) * 14.0 * min(1.0, total_signals / 6.0))
    slip_pts = max(-20.0, min(5.0, slip_pts))

    raw_score = BASE_SCORE + wr_pts + roi_pts + pnl_turnover_pts + slip_pts
    score = round(max(0.0, min(100.0, raw_score)), 1)

    # Transparent tier classification rules
    if cm >= 6 and (r_pnl < 0.0 or score < 35.0):
        tier = "weak"
    elif cm < 8:
        tier = "low_sample"
    elif (
        r_pnl > 0.0
        and roi_pct is not None
        and roi_pct >= 5.0
        and (avg_buy_slippage_pct is None or float(avg_buy_slippage_pct) <= 2.0)
        and score >= 65.0
    ):
        tier = "top"
    else:
        tier = "unstable"

    return {
        "whale_score": score,
        "whale_tier": tier,
        "whale_tier_label_ru": TIER_LABELS_RU[tier],
        "adjusted_win_rate_pct": round(adj_wr * 100.0, 1),
        "raw_win_rate_pct": round(raw_wr * 100.0, 1) if decided > 0 else 0.0,
        "sample_weight": round(sample_weight, 2),
        "roi_pct": round(roi_pct, 1) if roi_pct is not None else None,
        "skip_slippage_share_pct": round(skip_share * 100.0, 1),
        "score_breakdown": {
            "base": BASE_SCORE,
            "win_rate": round(wr_pts, 1),
            "roi": round(roi_pts, 1),
            "pnl_turnover": round(pnl_turnover_pts, 1),
            "slippage": round(slip_pts, 1),
            "sample_weight": round(sample_weight, 2),
            "adjusted_win_rate_pct": round(adj_wr * 100.0, 1),
            "closed_markets": cm,
        },
    }


def enrich_and_rank_whales(wallets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute Whale Score/tier for every wallet dict in-place, sort by smart score, and set rank."""
    for w in wallets:
        closed_markets = _si(
            w.get("closed_markets"),
            _si(w.get("closed_positions_count"), _si(w.get("wins")) + _si(w.get("losses"))),
        )
        buys = _si(w.get("buys"))
        wins = _si(w.get("wins"))
        losses = _si(w.get("losses"))
        closed_turnover = _sf(w.get("closed_turnover_usd"))
        realized_pnl = _sf(w.get("realized_pnl_usd"))
        avg_slip_raw = w.get("avg_buy_slippage_pct")
        avg_slip = float(avg_slip_raw) if avg_slip_raw is not None else None
        skip_slip = _si(w.get("skip_slippage"))

        rating = compute_whale_rating(
            closed_markets=closed_markets,
            buys=buys,
            wins=wins,
            losses=losses,
            closed_turnover_usd=closed_turnover,
            realized_pnl_usd=realized_pnl,
            avg_buy_slippage_pct=avg_slip,
            skip_slippage=skip_slip,
        )
        w.update(rating)
        w["closed_markets"] = closed_markets
        w["win_rate_pct"] = rating["raw_win_rate_pct"]

    wallets.sort(
        key=lambda x: (
            _sf(x.get("whale_score")),
            _sf(x.get("realized_pnl_usd")),
            _si(x.get("closed_markets")),
            _si(x.get("buys")),
        ),
        reverse=True,
    )
    for idx, w in enumerate(wallets, start=1):
        w["rank"] = idx
    return wallets
