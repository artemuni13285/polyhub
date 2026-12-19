"""Detector B: Logical cross-market implication (`A => B`) and mutual exclusion (`MUTEX`) arb builder."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from .orderbook import LegSpec
from .polymarket_api import parse_iso_utc


@dataclass(slots=True)
class PairArbSpec:
    pair_id: int
    arb_group_key: str
    strategy_kind: str  # "IMPLICATION_PAIR" | "MUTEX_PAIR"
    relation_type: str  # "IMPLICATION_A_TO_B" | "IMPLICATION_B_TO_A" | "MUTEX"
    title: str
    event_slug: str
    days_to_expiry: float
    legs: list[LegSpec]
    guaranteed_min_payout_per_set: float = 1.0
    max_payout_per_set: float = 2.0


def simulate_pair_world_payout(
    relation_type: str,
    *,
    a_yes: bool,
    b_yes: bool,
    shares: float,
) -> float:
    """Compute exact dollar payout of the arbitrage legs in a given world state `(a_yes, b_yes)`.

    - `IMPLICATION_A_TO_B` (`A => B`): holds `NO_A + YES_B`.
      Valid worlds: (1,1) -> $1*Q, (0,1) -> $2*Q, (0,0) -> $1*Q.
    - `IMPLICATION_B_TO_A` (`B => A`): holds `NO_B + YES_A`.
      Valid worlds: (1,1) -> $1*Q, (1,0) -> $2*Q, (0,0) -> $1*Q.
    - `MUTEX` (`NOT(A and B)`): holds `NO_A + NO_B`.
      Valid worlds: (1,0) -> $1*Q, (0,1) -> $1*Q, (0,0) -> $2*Q.
    """
    q = float(shares)
    rel = str(relation_type).upper()
    if rel == "IMPLICATION_A_TO_B":
        leg1 = q if (not a_yes) else 0.0  # NO_A
        leg2 = q if b_yes else 0.0  # YES_B
        return leg1 + leg2
    if rel == "IMPLICATION_B_TO_A":
        leg1 = q if (not b_yes) else 0.0  # NO_B
        leg2 = q if a_yes else 0.0  # YES_A
        return leg1 + leg2
    if rel == "MUTEX":
        leg1 = q if (not a_yes) else 0.0  # NO_A
        leg2 = q if (not b_yes) else 0.0  # NO_B
        return leg1 + leg2
    raise ValueError(f"Unsupported relation_type: {relation_type}")


def build_pair_arb_spec(
    pair_row: Mapping[str, Any],
    *,
    now_utc: datetime | None = None,
    min_hours_to_expiry: float = 1.0,
    max_days_to_expiry: float = 30.0,
) -> tuple[PairArbSpec | None, str]:
    """Build exact 2-leg arbitrage specification from a confirmed `arb_pairs` row."""
    now = now_utc or datetime.now(timezone.utc)
    rel = str(pair_row.get("relation_type") or "").upper()
    if rel not in ("IMPLICATION_A_TO_B", "IMPLICATION_B_TO_A", "MUTEX"):
        return None, "invalid_relation"

    dt_a = parse_iso_utc(str(pair_row.get("end_date_a") or ""))
    dt_b = parse_iso_utc(str(pair_row.get("end_date_b") or ""))
    if dt_a is None or dt_b is None:
        return None, "missing_end_date"

    sec_a = (dt_a - now).total_seconds()
    sec_b = (dt_b - now).total_seconds()
    min_hours = min(sec_a, sec_b) / 3600.0
    max_days = max(sec_a, sec_b) / 86400.0
    if min_hours < min_hours_to_expiry:
        return None, "expired_or_too_close"
    if max_days > max_days_to_expiry:
        return None, "beyond_max_horizon"

    cid_a = str(pair_row["condition_id_a"])
    cid_b = str(pair_row["condition_id_b"])
    q_a = str(pair_row["question_a"])
    q_b = str(pair_row["question_b"])
    slug_a = str(pair_row.get("event_slug_a") or cid_a[:12])
    slug_b = str(pair_row.get("event_slug_b") or cid_b[:12])
    end_a = dt_a.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_b = dt_b.strftime("%Y-%m-%dT%H:%M:%SZ")
    fr_a = float(pair_row.get("fee_rate_a", 0.01))
    fe_a = float(pair_row.get("fee_exp_a", 1.0))
    fr_b = float(pair_row.get("fee_rate_b", 0.01))
    fe_b = float(pair_row.get("fee_exp_b", 1.0))

    if rel == "IMPLICATION_A_TO_B":
        # A => B : buy NO_A + YES_B
        leg1 = LegSpec(
            condition_id=cid_a,
            event_slug=slug_a,
            event_title=q_a,
            question=q_a,
            outcome="NO",
            side="NO",
            token_id=str(pair_row["no_token_a"]),
            end_date=end_a,
            fee_rate=fr_a,
            fee_exponent=fe_a,
        )
        leg2 = LegSpec(
            condition_id=cid_b,
            event_slug=slug_b,
            event_title=q_b,
            question=q_b,
            outcome="YES",
            side="YES",
            token_id=str(pair_row["yes_token_b"]),
            end_date=end_b,
            fee_rate=fr_b,
            fee_exponent=fe_b,
        )
        strategy_kind = "IMPLICATION_PAIR"
        arb_group_key = f"IMP:{cid_a[:16]}:{cid_b[:16]}"
        title = f"{q_a[:70]} ⇒ {q_b[:70]}"
    elif rel == "IMPLICATION_B_TO_A":
        # B => A : buy NO_B + YES_A
        leg1 = LegSpec(
            condition_id=cid_b,
            event_slug=slug_b,
            event_title=q_b,
            question=q_b,
            outcome="NO",
            side="NO",
            token_id=str(pair_row["no_token_b"]),
            end_date=end_b,
            fee_rate=fr_b,
            fee_exponent=fe_b,
        )
        leg2 = LegSpec(
            condition_id=cid_a,
            event_slug=slug_a,
            event_title=q_a,
            question=q_a,
            outcome="YES",
            side="YES",
            token_id=str(pair_row["yes_token_a"]),
            end_date=end_a,
            fee_rate=fr_a,
            fee_exponent=fe_a,
        )
        strategy_kind = "IMPLICATION_PAIR"
        arb_group_key = f"IMP:{cid_b[:16]}:{cid_a[:16]}"
        title = f"{q_b[:70]} ⇒ {q_a[:70]}"
    else:
        # MUTEX : buy NO_A + NO_B
        leg1 = LegSpec(
            condition_id=cid_a,
            event_slug=slug_a,
            event_title=q_a,
            question=q_a,
            outcome="NO",
            side="NO",
            token_id=str(pair_row["no_token_a"]),
            end_date=end_a,
            fee_rate=fr_a,
            fee_exponent=fe_a,
        )
        leg2 = LegSpec(
            condition_id=cid_b,
            event_slug=slug_b,
            event_title=q_b,
            question=q_b,
            outcome="NO",
            side="NO",
            token_id=str(pair_row["no_token_b"]),
            end_date=end_b,
            fee_rate=fr_b,
            fee_exponent=fe_b,
        )
        strategy_kind = "MUTEX_PAIR"
        arb_group_key = f"MUTEX:{cid_a[:16]}:{cid_b[:16]}"
        title = f"MUTEX: {q_a[:65]} ⊥ {q_b[:65]}"

    return (
        PairArbSpec(
            pair_id=int(pair_row["id"]),
            arb_group_key=arb_group_key,
            strategy_kind=strategy_kind,
            relation_type=rel,
            title=title,
            event_slug=slug_a,
            days_to_expiry=round(max_days, 4),
            legs=[leg1, leg2],
            guaranteed_min_payout_per_set=1.0,
            max_payout_per_set=2.0,
        ),
        "ok",
    )
