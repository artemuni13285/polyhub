"""Bucket range parser, partition completeness validator & window alignment utilities."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from .model import CountBucketBounds
from .orderbook import extract_fee_schedule


@dataclass(slots=True)
class ParsedBucketMarket:
    condition_id: str
    question: str
    label: str
    lower: int
    upper: int | None
    yes_token_id: str
    no_token_id: str
    end_date: str
    fee_rate: float
    fee_exponent: float
    tradable: bool
    closed: bool
    volume_usd: float


@dataclass(slots=True)
class PartitionValidationResult:
    valid: bool
    reason: str
    buckets: list[ParsedBucketMarket]


# Order matters: match range before less-than / greater-than to avoid partial hits
_RE_RANGE = re.compile(
    r"(?:between\s+)?(\d[\d,]*)\s*(?:-|–|—|\bto\b|\band\b)\s*(\d[\d,]*)",
    re.IGNORECASE,
)
_RE_LT = re.compile(
    r"(?:<\s*|under\s+|fewer\s+than\s+|less\s+than\s+|below\s+)(\d[\d,]*)",
    re.IGNORECASE,
)
_RE_LTE = re.compile(
    r"(?:<=\s*|≤\s*|at\s+most\s+|up\s+to\s+)(\d[\d,]*)|(\d[\d,]*)\s+or\s+(?:less|fewer)",
    re.IGNORECASE,
)
_RE_GTE_PLUS = re.compile(
    r"(\d[\d,]*)\s*\+|(\d[\d,]*)\s+or\s+(?:more|higher|above)|(?:>=\s*|≥\s*|at\s+least\s+)(\d[\d,]*)",
    re.IGNORECASE,
)
_RE_GT = re.compile(
    r"(?:>\s*|over\s+|more\s+than\s+|above\s+)(\d[\d,]*)",
    re.IGNORECASE,
)


def _to_int(raw: str) -> int:
    return int(raw.replace(",", "").strip())


def parse_bucket_bounds(raw_label: str, *, fallback_question: str = "") -> CountBucketBounds | None:
    """Parse count bucket bounds from `groupItemTitle` (or `question` fallback).

    Supported formats:
    - `<20`, `< 100`, `under 40`, `less than 20`, `fewer than 40` -> `[0, X - 1]`
    - `<= 19`, `19 or less`, `19 or fewer` -> `[0, X]`
    - `20-39`, `100–119`, `100 to 119`, `between 100 and 119` -> `[A, B]`
    - `580+`, `240 or more`, `>= 240`, `at least 240` -> `[Y, None]`
    - `> 579`, `more than 579`, `over 579` -> `[Y + 1, None]`
    """
    candidates: list[tuple[str, bool]] = []
    if raw_label and raw_label.strip():
        candidates.append((raw_label.strip(), False))
    if fallback_question and fallback_question.strip():
        candidates.append((fallback_question.strip(), True))

    for text, is_question in candidates:
        # For full question strings, strip date patterns like "December 15-22" or "Dec 15 - Dec 22" first
        cleaned = text
        if is_question:
            cleaned = re.sub(
                r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}(?:\s*[-–—]\s*(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+)?\d{1,2})?(?:,?\s*\d{4})?",
                " ",
                cleaned,
                flags=re.IGNORECASE,
            )

        m_range = _RE_RANGE.search(cleaned)
        if m_range:
            lo = _to_int(m_range.group(1))
            hi = _to_int(m_range.group(2))
            if 0 <= lo <= hi:
                canonical = raw_label.strip() if raw_label.strip() else f"{lo}-{hi}"
                return CountBucketBounds(label=canonical, lower=lo, upper=hi)

        m_lte = _RE_LTE.search(cleaned)
        if m_lte:
            num_s = m_lte.group(1) or m_lte.group(2)
            hi = _to_int(num_s)
            if hi >= 0:
                canonical = raw_label.strip() if raw_label.strip() else f"0-{hi}"
                return CountBucketBounds(label=canonical, lower=0, upper=hi)

        m_lt = _RE_LT.search(cleaned)
        if m_lt:
            bound = _to_int(m_lt.group(1))
            if bound >= 1:
                canonical = raw_label.strip() if raw_label.strip() else f"<{bound}"
                return CountBucketBounds(label=canonical, lower=0, upper=bound - 1)

        m_gte = _RE_GTE_PLUS.search(cleaned)
        if m_gte:
            num_s = m_gte.group(1) or m_gte.group(2) or m_gte.group(3)
            lo = _to_int(num_s)
            if lo >= 0:
                canonical = raw_label.strip() if raw_label.strip() else f"{lo}+"
                return CountBucketBounds(label=canonical, lower=lo, upper=None)

        m_gt = _RE_GT.search(cleaned)
        if m_gt:
            bound = _to_int(m_gt.group(1))
            if bound >= 0:
                canonical = raw_label.strip() if raw_label.strip() else f"{bound + 1}+"
                return CountBucketBounds(label=canonical, lower=bound + 1, upper=None)

    return None


def _parse_json_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val]
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed]
        except json.JSONDecodeError:
            return []
    return []


def parse_and_validate_event_buckets(
    event: Mapping[str, Any],
    *,
    default_fee_rate: float = 0.01,
    default_fee_exponent: float = 1.0,
) -> PartitionValidationResult:
    """Parse every bucket market in a Polymarket count event and verify full contiguous partition `[0, +inf)`."""
    markets = event.get("markets")
    if not isinstance(markets, Sequence) or isinstance(markets, (str, bytes)) or len(markets) < 3:
        return PartitionValidationResult(valid=False, reason="too_few_markets", buckets=[])

    parsed: list[ParsedBucketMarket] = []
    for m in markets:
        if not isinstance(m, Mapping):
            continue
        # Ignore archived/placeholder shells with no conditionId
        cid = str(m.get("conditionId") or "").strip()
        if not cid:
            continue
        if bool(m.get("archived")):
            continue
        # Skip empty/uninitialized placeholder markets (e.g., "Other" or blank question without bounds)
        question = str(m.get("question") or "").strip()
        raw_label = str(m.get("groupItemTitle") or "").strip()
        bounds = parse_bucket_bounds(raw_label, fallback_question=question)
        if bounds is None:
            return PartitionValidationResult(
                valid=False,
                reason=f"unparseable_bucket:{raw_label or question[:40]}",
                buckets=[],
            )

        outcomes = [o.lower() for o in _parse_json_list(m.get("outcomes"))]
        token_ids = _parse_json_list(m.get("clobTokenIds"))
        yes_tid = ""
        no_tid = ""
        if len(outcomes) >= 2 and len(token_ids) >= 2:
            for o, tid in zip(outcomes, token_ids):
                if o == "yes":
                    yes_tid = tid
                elif o == "no":
                    no_tid = tid
        elif len(token_ids) >= 2:
            yes_tid, no_tid = token_ids[0], token_ids[1]

        fee_rate, fee_exp = extract_fee_schedule(
            m,
            default_rate=default_fee_rate,
            default_exponent=default_fee_exponent,
        )
        closed = bool(m.get("closed"))
        active = bool(m.get("active", True))
        accepting = m.get("acceptingOrders")
        accepting_ok = True if accepting is None else bool(accepting)
        tradable = active and (not closed) and accepting_ok and bool(yes_tid) and bool(no_tid)

        try:
            vol = float(m.get("volumeNum") or m.get("volume") or 0.0)
        except (TypeError, ValueError):
            vol = 0.0

        parsed.append(
            ParsedBucketMarket(
                condition_id=cid,
                question=question,
                label=bounds.label,
                lower=bounds.lower,
                upper=bounds.upper,
                yes_token_id=yes_tid,
                no_token_id=no_tid,
                end_date=str(m.get("endDate") or event.get("endDate") or "").strip(),
                fee_rate=fee_rate,
                fee_exponent=fee_exp,
                tradable=tradable,
                closed=closed,
                volume_usd=vol,
            )
        )

    if len(parsed) < 3:
        return PartitionValidationResult(valid=False, reason="too_few_parsed_buckets", buckets=[])

    # Sort by (lower, upper_or_inf)
    parsed.sort(key=lambda b: (b.lower, 10**9 if b.upper is None else b.upper))

    # Strict partition checks:
    # 1. Must start at 0
    if parsed[0].lower != 0:
        return PartitionValidationResult(
            valid=False,
            reason=f"missing_zero_lower_bound:{parsed[0].lower}",
            buckets=[],
        )

    # 2. Must end with an open upper tail (upper is None)
    if parsed[-1].upper is not None:
        return PartitionValidationResult(
            valid=False,
            reason=f"missing_open_upper_tail:{parsed[-1].label}",
            buckets=[],
        )

    # 3. Every interior bucket must have finite upper, and adjacent buckets must be strictly contiguous with no overlaps
    for i in range(len(parsed) - 1):
        cur = parsed[i]
        nxt = parsed[i + 1]
        if cur.upper is None:
            return PartitionValidationResult(
                valid=False,
                reason=f"interior_open_tail:{cur.label}",
                buckets=[],
            )
        expected_next_lower = cur.upper + 1
        if nxt.lower < expected_next_lower:
            return PartitionValidationResult(
                valid=False,
                reason=f"overlap:{cur.label}_vs_{nxt.label}",
                buckets=[],
            )
        if nxt.lower > expected_next_lower:
            return PartitionValidationResult(
                valid=False,
                reason=f"gap:{cur.label}_to_{nxt.label}",
                buckets=[],
            )

    return PartitionValidationResult(valid=True, reason="ok", buckets=parsed)


def extract_slug_from_market_link(market_link: str | None) -> str | None:
    """Extract Polymarket event slug from `https://polymarket.com/event/<slug>`."""
    if not market_link or not isinstance(market_link, str):
        return None
    parsed = urlparse(market_link.strip())
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0].lower() == "event":
        return parts[1].strip()
    return None


def parse_iso_utc(value: str | None) -> datetime | None:
    """Parse ISO-8601 UTC timestamp (`...Z` or offset) into timezone-aware UTC datetime."""
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_window_alignment(
    *,
    tracker_end_utc: datetime,
    gamma_event: Mapping[str, Any],
    max_drift_hours: float = 2.5,
) -> tuple[bool, str]:
    """Verify tracker window end timestamp aligns with Gamma event `endDate` (catches TZ/schedule mismatch)."""
    gamma_end = parse_iso_utc(str(gamma_event.get("endDate") or ""))
    if gamma_end is None:
        return False, "missing_gamma_end_date"
    drift_h = abs((tracker_end_utc - gamma_end).total_seconds()) / 3600.0
    if drift_h > max_drift_hours:
        return False, f"end_date_mismatch_hours={drift_h:.2f}"
    return True, "ok"
