"""Step 1 pure-Python prefilter and UMA anti-dispute guards (zero LLM calls) for sim_poly_bonds."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .orderbook import extract_best_bid_ask, extract_fee_schedule
from .polymarket_api import parse_iso_utc, parse_json_list


@dataclass(slots=True)
class BondCandidate:
    condition_id: str
    event_slug: str
    market_slug: str
    question: str
    description: str
    end_date: str
    hours_to_end: float  # negative means endDate already passed
    uma_status: str
    volume_usd: float
    target_outcome: str  # "YES" | "NO"
    target_token_id: str
    opposite_token_id: str
    gamma_target_price: float
    gamma_opposite_price: float
    fee_rate: float
    fee_exponent: float
    settlement_cue: str  # "uma_proposed" | "past_end_date"
    priority_tier: int  # 1 (highest: proposed or ended <=96h ago), 3 (ended >96h ago)


@dataclass(slots=True)
class DisputeReject:
    condition_id: str
    event_slug: str
    question: str
    outcome: str
    price: float
    volume_usd: float
    details: str


@dataclass(slots=True)
class DeadlineReject:
    condition_id: str
    event_slug: str
    question: str
    outcome: str
    price: float
    volume_usd: float
    end_date: str
    hours_to_end: float
    details: str


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        x = float(val)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def is_uma_disputed(uma_status: str | None) -> bool:
    s = str(uma_status or "").strip().lower()
    return "disput" in s or "challenge" in s or "flag" in s


def is_uma_proposed(uma_status: str | None) -> bool:
    s = str(uma_status or "").strip().lower()
    return s == "proposed"


def is_deadline_reached_or_proposed(
    *,
    end_date: str | datetime | None,
    uma_status: str | None,
    now_utc: datetime,
) -> tuple[bool, str | None]:
    """Hard Python deadline lock preventing pre-deadline LLM hallucinations (UTC/ET mixups).

    Allows verification/entry STRICTLY ONLY if:
      1. `umaResolutionStatus == "proposed"`, OR
      2. `now_utc >= end_date` (UTC market deadline has already been reached/passed).

    Otherwise returns `(False, detail)` for `SKIP_BEFORE_DEADLINE`.
    """
    if is_uma_proposed(uma_status):
        return True, None

    now = now_utc.astimezone(timezone.utc) if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    if isinstance(end_date, datetime):
        end_dt: datetime | None = (
            end_date.astimezone(timezone.utc) if end_date.tzinfo is not None else end_date.replace(tzinfo=timezone.utc)
        )
    else:
        end_dt = parse_iso_utc(str(end_date) if end_date else None)

    if end_dt is None:
        return False, f"missing_end_date;uma_status={str(uma_status or 'none').strip() or 'none'}"

    if now >= end_dt:
        return True, None

    rem_hours = (end_dt - now).total_seconds() / 3600.0
    return (
        False,
        f"now_utc={now.strftime('%Y-%m-%dT%H:%M:%SZ')}<end_date={end_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        f"(rem={rem_hours:.2f}h);uma_status={str(uma_status or 'none').strip() or 'none'}",
    )


def _extract_event_slug(market: Mapping[str, Any]) -> str:
    events = market.get("events")
    if isinstance(events, list) and events and isinstance(events[0], Mapping):
        slug = str(events[0].get("slug") or events[0].get("id") or "").strip()
        if slug:
            return slug
    return str(market.get("eventSlug") or market.get("slug") or market.get("conditionId") or "").strip()


def extract_bond_candidates(
    markets: Sequence[Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
    min_price: float = 0.94,
    max_price: float = 0.992,
    min_volume_usd: float = 10000.0,
    max_hours_to_end: float = 72.0,
    default_fee_rate: float = 0.01,
    default_fee_exponent: float = 1.0,
    deadline_rejects_out: list[DeadlineReject] | None = None,
) -> tuple[list[BondCandidate], list[DisputeReject]]:
    """Step 1 Python prefilter (zero LLM calls).

    Returns `(candidates, immediate_dispute_rejects)`:
    - Filters active binary Yes/No markets with `volume >= $10,000`.
    - Immediately flags any high-prob market with `umaResolutionStatus` containing `disputed` as `DisputeReject`.
    - Hard Python deadline lock: passes STRICTLY ONLY when `umaResolutionStatus == "proposed"` OR `now_utc >= endDate`
      (no `<=72h` pre-deadline exception; rejected pre-deadline markets are appended to `deadline_rejects_out` for
      `SKIP_BEFORE_DEADLINE`).
    - Uses a narrow Gamma pre-window `[min_price - 0.02, min(0.997, max_price + 0.005)]` before exact CLOB VWAP validation.
    """
    now = now_utc or datetime.now(timezone.utc)
    gamma_min = max(0.85, min_price - 0.02)
    gamma_max = min(0.997, max_price + 0.005)

    seen_cids: set[str] = set()
    candidates: list[BondCandidate] = []
    dispute_rejects: list[DisputeReject] = []

    for m in markets:
        if not isinstance(m, Mapping):
            continue
        if m.get("closed") is True or m.get("active") is False:
            continue
        if m.get("acceptingOrders") is False or m.get("enableOrderBook") is False:
            continue

        cid = str(m.get("conditionId") or "").strip()
        if not cid or cid.lower() in seen_cids:
            continue

        vol = _safe_float(m.get("volumeNum") or m.get("volumeClob") or m.get("volume"), 0.0)
        if vol < min_volume_usd:
            continue

        outcomes = [str(o).strip().upper() for o in parse_json_list(m.get("outcomes"))]
        token_ids = [str(t).strip() for t in parse_json_list(m.get("clobTokenIds"))]
        raw_prices = parse_json_list(m.get("outcomePrices"))
        if len(outcomes) != 2 or "YES" not in outcomes or "NO" not in outcomes:
            continue
        yes_idx = outcomes.index("YES")
        no_idx = outcomes.index("NO")
        if max(yes_idx, no_idx) >= len(token_ids) or max(yes_idx, no_idx) >= len(raw_prices):
            continue

        yes_px = _safe_float(raw_prices[yes_idx], -1.0)
        no_px = _safe_float(raw_prices[no_idx], -1.0)
        if not (0.0 < yes_px < 1.0 and 0.0 < no_px < 1.0):
            continue

        if yes_px >= no_px:
            target_outcome = "YES"
            target_px = yes_px
            opp_px = no_px
            target_tok = token_ids[yes_idx]
            opp_tok = token_ids[no_idx]
        else:
            target_outcome = "NO"
            target_px = no_px
            opp_px = yes_px
            target_tok = token_ids[no_idx]
            opp_tok = token_ids[yes_idx]

        if not (gamma_min <= target_px <= gamma_max):
            continue

        question = str(m.get("question") or "").strip()
        if not question:
            continue
        description = str(m.get("description") or "").strip()
        event_slug = _extract_event_slug(m)
        market_slug = str(m.get("slug") or cid).strip()
        uma_status = str(m.get("umaResolutionStatus") or "").strip().lower()

        end_raw = m.get("endDate") or m.get("endDateIso")
        end_dt = parse_iso_utc(str(end_raw) if end_raw else None)
        hours_to_end = ((end_dt - now).total_seconds() / 3600.0) if end_dt is not None else 9999.0

        seen_cids.add(cid.lower())

        # Hard pre-LLM anti-dispute filter on Gamma UMA status
        if is_uma_disputed(uma_status):
            dispute_rejects.append(
                DisputeReject(
                    condition_id=cid,
                    event_slug=event_slug,
                    question=question,
                    outcome=target_outcome,
                    price=target_px,
                    volume_usd=vol,
                    details=f"gamma_uma_status={uma_status}",
                )
            )
            continue

        # Hard Python deadline lock: allow STRICTLY ONLY `umaResolutionStatus == "proposed"` OR `now_utc >= end_date`
        deadline_ok, deadline_detail = is_deadline_reached_or_proposed(
            end_date=end_dt,
            uma_status=uma_status,
            now_utc=now,
        )
        if not deadline_ok:
            if deadline_rejects_out is not None:
                deadline_rejects_out.append(
                    DeadlineReject(
                        condition_id=cid,
                        event_slug=event_slug,
                        question=question,
                        outcome=target_outcome,
                        price=target_px,
                        volume_usd=vol,
                        end_date=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if end_dt else "",
                        hours_to_end=round(hours_to_end, 2),
                        details=deadline_detail or "before_deadline",
                    )
                )
            continue

        if is_uma_proposed(uma_status):
            cue = "uma_proposed"
            tier = 1
        else:
            cue = "past_end_date"
            tier = 1 if abs(hours_to_end) <= 96.0 else 3

        fee_rate, fee_exp = extract_fee_schedule(
            m,
            default_rate=default_fee_rate,
            default_exponent=default_fee_exponent,
        )

        candidates.append(
            BondCandidate(
                condition_id=cid,
                event_slug=event_slug,
                market_slug=market_slug,
                question=question,
                description=description,
                end_date=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if end_dt else "",
                hours_to_end=round(hours_to_end, 2),
                uma_status=uma_status,
                volume_usd=round(vol, 2),
                target_outcome=target_outcome,
                target_token_id=target_tok,
                opposite_token_id=opp_tok,
                gamma_target_price=round(target_px, 6),
                gamma_opposite_price=round(opp_px, 6),
                fee_rate=fee_rate,
                fee_exponent=fee_exp,
                settlement_cue=cue,
                priority_tier=tier,
            )
        )

    # Prioritize: tier 1 (proposed / ended <= 96h) -> tier 2 (<= 72h left) -> tier 3 (stale past-end), then volume desc
    candidates.sort(key=lambda c: (c.priority_tier, -c.volume_usd))
    return candidates, dispute_rejects


def check_book_dispute_signals(
    target_book: Mapping[str, Any] | None,
    opposite_book: Mapping[str, Any] | None,
    *,
    uma_status: str = "",
    max_spread: float = 0.03,
    max_opposite_best_bid: float = 0.08,
) -> tuple[bool, str | None]:
    """Hard pre-LLM CLOB anti-dispute guard.

    Rejects (`SKIP_DISPUTE_RISK`) if:
    1. `umaResolutionStatus` indicates a dispute;
    2. Target orderbook spread `best_ask - best_bid > $0.03`;
    3. Opposite side has suspicious buy demand (`opposite_best_bid > $0.08`).
    """
    if is_uma_disputed(uma_status):
        return False, f"uma_status={uma_status}"

    t_bid, t_ask = extract_best_bid_ask(target_book)
    if t_ask > 0.0 and t_bid > 0.0 and (t_ask - t_bid) > max_spread + 1e-9:
        return False, f"wide_spread={t_ask - t_bid:.4f}>max_{max_spread:.2f}"

    opp_bid, _ = extract_best_bid_ask(opposite_book)
    if opp_bid > max_opposite_best_bid + 1e-9:
        return False, f"opposite_best_bid={opp_bid:.4f}>max_{max_opposite_best_bid:.2f}"

    return True, None
