"""Detector A: Multi-outcome NegRisk complete-partition basket arbitrage (`NEGRISK_BASKET`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from .orderbook import LegSpec, extract_fee_schedule
from .polymarket_api import parse_iso_utc, parse_json_list

_OTHER_LABEL_RE = re.compile(
    r"\b(?:other|any other|someone else|field|none of the above|none|no one|draw|tie|neither)\b",
    re.IGNORECASE,
)
_PLACEHOLDER_RE = re.compile(
    r"\b(?:placeholder|person\s+[a-z]|player\s+[a-z]|candidate\s+[a-z]|option\s+[a-z]|team\s+[a-z]|other\s+\d+)\b",
    re.IGNORECASE,
)
_INCOMPLETE_DESC_RE = re.compile(
    r"(?:if none of the listed|all markets? (?:will )?resolve(?:s)? to no|resolve(?:s)? to no if (?:none|neither|cancelled|postponed)|not listed above)",
    re.IGNORECASE,
)
_RANGE_LOWER_TAIL_RE = re.compile(
    r"(?:<|<=|≤|\bunder\b|\bbelow\b|\bor less\b|\bor fewer\b|\bfewer than\b|\bless than\b|\b0\b|\bnone\b|\bno cuts?\b|\bno hikes?\b)",
    re.IGNORECASE,
)
_RANGE_UPPER_TAIL_RE = re.compile(
    r"(?:>|>=|≥|\+|\bover\b|\babove\b|\bor more\b|\bor higher\b|\bmore than\b|\bgreater than\b|\bat least\b)",
    re.IGNORECASE,
)
_NUMERIC_BUCKET_RE = re.compile(
    r"(?:^\s*[<>≤≥]?\s*\$?\d+(?:\.\d+)?(?:\s*(?:[-–—to]+\s*\$?\d+|%|\$|bps|°|k|m|b|\+|\s+or\s+(?:more|less|fewer|higher|lower)|\s+[a-z]+))|\d+\s*[-–—]\s*\d+)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class NegRiskCandidate:
    arb_group_key: str
    event_slug: str
    event_title: str
    days_to_expiry: float
    gamma_yes_sum: float
    legs: list[LegSpec]
    has_other_outcome: bool


def _is_market_eliminated_no(market: dict[str, Any]) -> bool:
    """Return True if a closed sub-market unambiguously resolved to NO (YES <= 0.01)."""
    if not market.get("closed"):
        return False
    outcomes = [str(o).strip().lower() for o in parse_json_list(market.get("outcomes"))]
    raw_prices = parse_json_list(market.get("outcomePrices"))
    if "yes" not in outcomes or len(raw_prices) < len(outcomes):
        return False
    try:
        yes_px = float(raw_prices[outcomes.index("yes")])
    except (TypeError, ValueError):
        return False
    return yes_px <= 0.01


def _is_market_already_won(market: dict[str, Any]) -> bool:
    if not market.get("closed"):
        return False
    outcomes = [str(o).strip().lower() for o in parse_json_list(market.get("outcomes"))]
    raw_prices = parse_json_list(market.get("outcomePrices"))
    if "yes" not in outcomes or len(raw_prices) < len(outcomes):
        return False
    try:
        yes_px = float(raw_prices[outcomes.index("yes")])
    except (TypeError, ValueError):
        return False
    return yes_px >= 0.50


def check_negrisk_complete_partition(
    event: dict[str, Any],
    *,
    now_utc: datetime | None = None,
    min_outcomes: int = 3,
    max_outcomes: int = 15,
    min_hours_to_expiry: float = 1.0,
    max_days_to_expiry: float = 30.0,
    default_fee_rate: float = 0.01,
    default_fee_exponent: float = 1.0,
) -> tuple[NegRiskCandidate | None, str]:
    """Validate that a Gamma `negRisk` event forms a complete mutually exclusive partition.

    Rejects:
    - Non-NegRisk or closed events
    - Events where an outcome already resolved YES
    - Events with `negRiskAugmented=True` or `negRiskOther=True` lacking an active tradable `"Other"` leg
    - Events with untradable/non-accepting open sub-markets or placeholder slots
    - Numeric/interval bucket ladders missing an open lower or upper tail (without `"Other"`)
    - Rules explicitly stating all markets resolve NO if none of the listed occur (without `"Other"`/`"None"`)
    - Outcome count outside `[min_outcomes, max_outcomes]` or horizon outside `[min_hours, max_days]`
    """
    now = now_utc or datetime.now(timezone.utc)
    if not (event.get("negRisk") or event.get("enableNegRisk")):
        return None, "not_negrisk"
    if event.get("closed") is True or event.get("active") is False:
        return None, "event_closed"

    ev_slug = str(event.get("slug") or event.get("id") or "").strip()
    ev_title = str(event.get("title") or ev_slug).strip()
    ev_desc = str(event.get("description") or "").strip()
    ev_end_raw = event.get("endDate") or event.get("endDateIso")
    markets = event.get("markets")
    if not ev_slug or not isinstance(markets, list) or not markets:
        return None, "empty_markets"

    open_markets: list[dict[str, Any]] = []
    for m in markets:
        if not isinstance(m, dict):
            continue
        if _is_market_already_won(m):
            return None, "already_resolved_winner"
        if m.get("closed"):
            if _is_market_eliminated_no(m):
                continue
            # Closed market whose outcome is still ambiguous -> cannot guarantee complete remaining partition
            return None, "closed_unsettled_leg"
        # Active/open market must be tradable on CLOB
        if m.get("acceptingOrders") is False or m.get("enableOrderBook") is False:
            return None, "untradable_open_leg"
        label_check = f"{m.get('groupItemTitle') or ''} {m.get('question') or ''}"
        if _PLACEHOLDER_RE.search(label_check):
            return None, "placeholder_leg_present"
        open_markets.append(m)

    if len(open_markets) < min_outcomes or len(open_markets) > max_outcomes:
        return None, f"outcome_count_out_of_range:{len(open_markets)}"

    legs: list[LegSpec] = []
    labels: list[str] = []
    combined_rules: list[str] = [ev_desc]
    gamma_yes_sum = 0.0
    max_expiry_days = 0.0
    min_expiry_hours = float("inf")

    for m in open_markets:
        cid = str(m.get("conditionId") or "").strip()
        if not cid:
            return None, "missing_condition_id"
        outcomes = [str(o).strip().lower() for o in parse_json_list(m.get("outcomes"))]
        token_ids = [str(t).strip() for t in parse_json_list(m.get("clobTokenIds"))]
        raw_prices = parse_json_list(m.get("outcomePrices"))

        if len(outcomes) != 2 or "yes" not in outcomes or "no" not in outcomes:
            return None, "non_binary_submarket"
        yes_idx = outcomes.index("yes")
        if yes_idx >= len(token_ids) or not token_ids[yes_idx]:
            return None, "missing_yes_token"

        if yes_idx < len(raw_prices):
            try:
                gamma_yes_sum += float(raw_prices[yes_idx])
            except (TypeError, ValueError):
                return None, "invalid_gamma_price"
        else:
            return None, "missing_gamma_price"

        m_end_raw = m.get("endDate") or m.get("endDateIso") or ev_end_raw
        end_dt = parse_iso_utc(str(m_end_raw) if m_end_raw else None)
        if end_dt is None:
            return None, "missing_end_date"
        sec_left = (end_dt - now).total_seconds()
        hours_left = sec_left / 3600.0
        days_left = sec_left / 86400.0
        min_expiry_hours = min(min_expiry_hours, hours_left)
        max_expiry_days = max(max_expiry_days, days_left)

        group_title = str(m.get("groupItemTitle") or "").strip()
        question = str(m.get("question") or ev_title).strip()
        labels.append(group_title or question)
        m_desc = str(m.get("description") or "").strip()
        if m_desc:
            combined_rules.append(m_desc)

        fee_rate, fee_exp = extract_fee_schedule(
            m,
            default_rate=default_fee_rate,
            default_exponent=default_fee_exponent,
        )
        legs.append(
            LegSpec(
                condition_id=cid,
                event_slug=ev_slug,
                event_title=ev_title,
                question=question,
                outcome=group_title or "YES",
                side="YES",
                token_id=token_ids[yes_idx],
                end_date=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                fee_rate=fee_rate,
                fee_exponent=fee_exp,
            )
        )

    if min_expiry_hours < min_hours_to_expiry or max_expiry_days > max_days_to_expiry:
        return None, f"horizon_out_of_range:{max_expiry_days:.2f}d"

    has_other = any(_OTHER_LABEL_RE.search(lbl) for lbl in labels)

    # Augmented NegRisk events allow new unlisted outcomes or have an implicit "Other" slot.
    if event.get("negRiskAugmented") is True and not has_other:
        return None, "augmented_negrisk_without_other"

    if (event.get("negRiskOther") is True or any(m.get("negRiskOther") is True for m in open_markets)) and not has_other:
        return None, "missing_other_bucket"

    rules_blob = "\n".join(combined_rules)
    if _INCOMPLETE_DESC_RE.search(rules_blob) and not has_other:
        return None, "rules_allow_all_no_without_other"

    # Numeric/interval bucket completeness check: must include both open tails (or "Other")
    numeric_hits = sum(1 for lbl in labels if _NUMERIC_BUCKET_RE.search(lbl))
    if numeric_hits >= max(2, len(labels) // 2) and not has_other:
        has_lower = any(_RANGE_LOWER_TAIL_RE.search(lbl) for lbl in labels)
        has_upper = any(_RANGE_UPPER_TAIL_RE.search(lbl) for lbl in labels)
        if not (has_lower and has_upper):
            return None, "incomplete_numeric_range_tails"

    return (
        NegRiskCandidate(
            arb_group_key=f"NEGRISK:{ev_slug}",
            event_slug=ev_slug,
            event_title=ev_title,
            days_to_expiry=round(max_expiry_days, 4),
            gamma_yes_sum=round(gamma_yes_sum, 6),
            legs=legs,
            has_other_outcome=has_other,
        ),
        "ok",
    )


def discover_negrisk_candidates(
    events: Sequence[dict[str, Any]],
    *,
    now_utc: datetime | None = None,
    min_outcomes: int = 3,
    max_outcomes: int = 15,
    min_hours_to_expiry: float = 1.0,
    max_days_to_expiry: float = 30.0,
    gamma_sum_prefilter: float = 1.035,
    default_fee_rate: float = 0.01,
    default_fee_exponent: float = 1.0,
) -> tuple[list[NegRiskCandidate], dict[str, int]]:
    """Filter active Gamma events into valid complete-partition NegRisk candidates sorted by cheapest sum."""
    candidates: list[NegRiskCandidate] = []
    stats: dict[str, int] = {
        "events_total": len(events),
        "negrisk_events": 0,
        "valid_complete": 0,
        "prefilter_passed": 0,
    }

    for ev in events:
        if not isinstance(ev, dict):
            continue
        if not (ev.get("negRisk") or ev.get("enableNegRisk")):
            continue
        stats["negrisk_events"] += 1
        cand, reason = check_negrisk_complete_partition(
            ev,
            now_utc=now_utc,
            min_outcomes=min_outcomes,
            max_outcomes=max_outcomes,
            min_hours_to_expiry=min_hours_to_expiry,
            max_days_to_expiry=max_days_to_expiry,
            default_fee_rate=default_fee_rate,
            default_fee_exponent=default_fee_exponent,
        )
        if cand is None:
            stats[f"rej_{reason.split(':')[0]}"] = stats.get(f"rej_{reason.split(':')[0]}", 0) + 1
            continue
        stats["valid_complete"] += 1
        if cand.gamma_yes_sum <= gamma_sum_prefilter:
            stats["prefilter_passed"] += 1
            candidates.append(cand)

    candidates.sort(key=lambda c: c.gamma_yes_sum)
    return candidates, stats
