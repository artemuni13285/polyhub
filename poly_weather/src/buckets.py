from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True, slots=True)
class TempBucket:
    """Continuous temperature interval [low, high) corresponding to whole-degree rounding."""

    label: str
    unit: str  # "F" or "C"
    low: float  # -inf for lower tail, else integer - 0.5
    high: float  # +inf for upper tail, else integer + 0.5
    min_int: int | None  # None if lower tail
    max_int: int | None  # None if upper tail
    kind: str  # "below" | "range" | "exact" | "above"


# Number token supporting ASCII hyphen minus and Unicode minus sign
_NUM = r"[+-−]?\d+"
_DEG_UNIT = r"\s*°?\s*([FC])\b"

# Patterns ordered from most specific to simplest
_BELOW_SUFFIX_RE = re.compile(
    rf"^\s*({_NUM}){_DEG_UNIT}\s*(?:or\s+below|or\s+lower|or\s+less|and\s+below)\s*$",
    re.IGNORECASE,
)
_BELOW_PREFIX_RE = re.compile(
    rf"^\s*(?:<=|≤|below|under|less\s+than)\s*({_NUM}){_DEG_UNIT}\s*$",
    re.IGNORECASE,
)
_ABOVE_SUFFIX_RE = re.compile(
    rf"^\s*({_NUM}){_DEG_UNIT}\s*(?:or\s+higher|or\s+above|or\s+more|and\s+above|\+)\s*$",
    re.IGNORECASE,
)
_ABOVE_PREFIX_RE = re.compile(
    rf"^\s*(?:>=|≥|above|over|at\s+least)\s*({_NUM}){_DEG_UNIT}\s*$",
    re.IGNORECASE,
)
# Range: e.g. "44-45°F", "44–45°F", "-5--4°F", "-5 to -4°F", "44°F-45°F"
_RANGE_RE = re.compile(
    rf"^\s*({_NUM})\s*(?:°\s*[FC])?\s*(?:[-–—]|to)\s*({_NUM}){_DEG_UNIT}\s*$",
    re.IGNORECASE,
)
# Single exact integer degree: e.g. "5°C", "-12°C", "0°C"
_EXACT_RE = re.compile(
    rf"^\s*({_NUM}){_DEG_UNIT}\s*$",
    re.IGNORECASE,
)


def _to_int(raw: str) -> int:
    return int(raw.replace("−", "-").strip())


def parse_bucket_label(label: str) -> TempBucket | None:
    """Parse a Polymarket temperature bucket label into continuous half-integer bounds.

    Whole-degree rounding conventions (METAR / Weather Underground):
      - "41°F or below" / "≤ 41°F" -> (-inf, 41.5)
      - "44-45°F"                  -> [43.5, 45.5)
      - "5°C"                      -> [4.5, 5.5)
      - "50°F or higher" / "≥ 50°F"-> [49.5, +inf)
    """
    text = (label or "").strip().replace("º", "°")
    if not text:
        return None

    m = _BELOW_SUFFIX_RE.match(text)
    if m:
        val = _to_int(m.group(1))
        unit = m.group(2).upper()
        return TempBucket(
            label=label.strip(),
            unit=unit,
            low=-math.inf,
            high=val + 0.5,
            min_int=None,
            max_int=val,
            kind="below",
        )

    m = _BELOW_PREFIX_RE.match(text)
    if m:
        val = _to_int(m.group(1))
        unit = m.group(2).upper()
        # Note: "<=" or "≤ X" includes X -> (-inf, X + 0.5).
        # "below X" strictly (< X) vs "≤ X": handle strict "below"/"under" vs "≤"
        prefix = text.lower().lstrip()
        if prefix.startswith(("below", "under", "less")):
            max_int = val - 1
        else:
            max_int = val
        return TempBucket(
            label=label.strip(),
            unit=unit,
            low=-math.inf,
            high=max_int + 0.5,
            min_int=None,
            max_int=max_int,
            kind="below",
        )

    m = _ABOVE_SUFFIX_RE.match(text)
    if m:
        val = _to_int(m.group(1))
        unit = m.group(2).upper()
        return TempBucket(
            label=label.strip(),
            unit=unit,
            low=val - 0.5,
            high=math.inf,
            min_int=val,
            max_int=None,
            kind="above",
        )

    m = _ABOVE_PREFIX_RE.match(text)
    if m:
        val = _to_int(m.group(1))
        unit = m.group(2).upper()
        prefix = text.lower().lstrip()
        if prefix.startswith(("above", "over")):
            min_int = val + 1
        else:
            min_int = val
        return TempBucket(
            label=label.strip(),
            unit=unit,
            low=min_int - 0.5,
            high=math.inf,
            min_int=min_int,
            max_int=None,
            kind="above",
        )

    m = _RANGE_RE.match(text)
    if m:
        lo_i = _to_int(m.group(1))
        hi_i = _to_int(m.group(2))
        unit = m.group(3).upper()
        if lo_i > hi_i:
            lo_i, hi_i = hi_i, lo_i
        return TempBucket(
            label=label.strip(),
            unit=unit,
            low=lo_i - 0.5,
            high=hi_i + 0.5,
            min_int=lo_i,
            max_int=hi_i,
            kind="range",
        )

    m = _EXACT_RE.match(text)
    if m:
        val = _to_int(m.group(1))
        unit = m.group(2).upper()
        return TempBucket(
            label=label.strip(),
            unit=unit,
            low=val - 0.5,
            high=val + 0.5,
            min_int=val,
            max_int=val,
            kind="exact",
        )

    return None


def validate_bucket_partition(buckets: Sequence[TempBucket], expected_unit: str | None = None) -> tuple[bool, str]:
    """Verify that temperature buckets form an exact, gap-free partition of (-inf, +inf)."""
    if len(buckets) < 2:
        return False, "fewer_than_2_buckets"

    units = {b.unit for b in buckets}
    if len(units) != 1:
        return False, f"mixed_units:{sorted(units)}"
    unit = next(iter(units))
    if expected_unit and unit != expected_unit.upper():
        return False, f"unit_mismatch:got={unit},expected={expected_unit}"

    ordered = sorted(buckets, key=lambda b: (b.low, b.high))
    if not (math.isinf(ordered[0].low) and ordered[0].low < 0):
        return False, "missing_lower_tail"
    if not (math.isinf(ordered[-1].high) and ordered[-1].high > 0):
        return False, "missing_upper_tail"

    for i in range(len(ordered) - 1):
        curr = ordered[i]
        nxt = ordered[i + 1]
        if abs(curr.high - nxt.low) > 1e-9:
            return False, f"non_contiguous:{curr.label}({curr.high})->{nxt.label}({nxt.low})"

    return True, "ok"
