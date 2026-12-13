from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum


class MarketType(str, Enum):
    EXPIRY_ABOVE = "EXPIRY_ABOVE"
    EXPIRY_BELOW = "EXPIRY_BELOW"
    EXPIRY_RANGE = "EXPIRY_RANGE"
    ONE_TOUCH_UP = "ONE_TOUCH_UP"
    ONE_TOUCH_DOWN = "ONE_TOUCH_DOWN"


@dataclass(frozen=True, slots=True)
class ParsedCryptoMarket:
    asset: str  # "BTC" | "ETH" | "SOL"
    market_type: MarketType
    strike_low: float  # Primary strike K (or H/L), or K1 for EXPIRY_RANGE
    strike_high: float | None  # K2 for EXPIRY_RANGE, else None
    strike_label: str
    end_date_utc: datetime
    hours_to_expiry: float


@dataclass(frozen=True, slots=True)
class ParseOutcome:
    ok: bool
    skip_action: str | None  # None | SKIP_SHORT_TERM | SKIP_HORIZON | SKIP_PARSE
    reason: str
    parsed: ParsedCryptoMarket | None = None


# Asset detection (word-boundary strict)
_ASSET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("BTC", re.compile(r"\b(?:bitcoin|btc)\b", re.IGNORECASE)),
    ("ETH", re.compile(r"\b(?:ethereum|eth|ether)\b", re.IGNORECASE)),
    ("SOL", re.compile(r"\b(?:solana|sol)\b", re.IGNORECASE)),
)

# Hard rejection: short-term / scalping / Up or Down
_SHORT_TERM_RE = re.compile(
    r"(?:\bup\s+or\s+down\b|\bup\s*/\s*down\b|\b(?:1m|5m|15m|30m|1h|2h|4h)\b|"
    r"\b(?:5|15|30)[- ]?min(?:ute)?s?\b|\b(?:1|4)[- ]?hours?\b|\bhourly\b|\bintraday\b)",
    re.IGNORECASE,
)

# Hard rejection: cross-pairs, non-spot metrics, ambiguous multi-asset or non-price markets
_FORBIDDEN_TOPIC_RE = re.compile(
    r"(?:\b(?:eth\s*/\s*btc|btc\s*/\s*eth|sol\s*/\s*btc|btc\s*/\s*sol|sol\s*/\s*eth|eth\s*/\s*sol|"
    r"ethbtc|solbtc|soleth|dominance|market\s*cap|mcap|fdv|tvl|etf|inflows?|outflows?|flows?|"
    r"difficulty|hash\s*rate|hashrate|green\s+days?|red\s+days?|block\s+\d|gas\s+price|gas\s+fee|"
    r"open\s+interest|funding\s+rate|volume|transactions?|tps|staking|yield|apy|apr|ratio|"
    r"outperform|flip|flippening|halving|fork|upgrade|hack|exploit|sec\b|approval|ban|"
    r"microstrategy|strategy\s+inc|mstr|coinbase|blackrock|ibit|fbtc|gbtc|s&p|nasdaq|gold|silver|"
    r"all[- ]time\s+high|\bath\b|record\s+high|million|billion|trillion)\b)",
    re.IGNORECASE,
)

# Negations that invert meaning — reject rather than guess
_NEGATION_RE = re.compile(
    r"\b(?:not\s+(?:be\s+)?(?:above|below|over|under|between|reach|hit|dip|drop)|"
    r"never\s+(?:reach|hit|dip|drop|touch)|fail\s+to\s+(?:reach|hit|hold)|"
    r"won't|will\s+not)\b",
    re.IGNORECASE,
)

# Price token patterns:
# 1) Explicit dollar amount: $100,000 | $98,500.50 | $98k | $98.5k | $55
_DOLLAR_PRICE_RE = re.compile(
    r"\$\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*([kK])?(?![\w.%])"
)

# 2) Dollar-or-formatted price token (used only immediately inside structured strike patterns)
_PRICE_UNIT = r"(?:\$\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*([kK])?|(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?[kK])(?:\s*(?:usd|usdt))?)(?!\s*%)"

# Structured market patterns
_RANGE_BETWEEN_RE = re.compile(
    rf"\bbetween\s+{_PRICE_UNIT}\s+(?:and|&|to|-|–|—)\s+{_PRICE_UNIT}\b",
    re.IGNORECASE,
)
_RANGE_DASH_RE = re.compile(
    r"(\$\s*(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*[kK]?)\s*(?:-|–|—)\s*(\$\s*(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*[kK]?)",
    re.IGNORECASE,
)

_TOUCH_UP_RE = re.compile(
    rf"\b(?:hit|reach|touch|surpass|exceed|climb\s+to|rise\s+to|rally\s+to|pump\s+to|break\s+above)\s+"
    rf"(?:at\s+least\s+|above\s+|over\s+)?{_PRICE_UNIT}",
    re.IGNORECASE,
)
_TOUCH_DOWN_RE = re.compile(
    rf"\b(?:dip\s+to|drop\s+to|fall\s+to|crash\s+to|decline\s+to|sink\s+to|plunge\s+to|slip\s+to|"
    rf"retrace\s+to|break\s+below|fall\s+below|drop\s+below|dip\s+below)\s+"
    rf"(?:at\s+most\s+|below\s+|under\s+)?{_PRICE_UNIT}",
    re.IGNORECASE,
)
_ANY_TOUCH_VERB_RE = re.compile(
    r"\b(?:hit|reach|touch|dip|drop|fall|crash|decline|sink|plunge|slip|retrace|surpass|exceed|ever|at\s+any\s+time|before\s+dropping|or\s+lower|or\s+higher)\b",
    re.IGNORECASE,
)

_EXPIRY_ABOVE_RE = re.compile(
    rf"(?:\b(?:above|over|greater\s+than|more\s+than|higher\s+than|at\s+or\s+above|at\s+least)\s+|(?:>=|≥|>)\s*){_PRICE_UNIT}",
    re.IGNORECASE,
)
_EXPIRY_BELOW_RE = re.compile(
    rf"(?:\b(?:below|under|less\s+than|lower\s+than|at\s+or\s+below|at\s+most)\s+|(?:<=|≤|<)\s*){_PRICE_UNIT}",
    re.IGNORECASE,
)

# Rough sanity bounds per asset (USD) to prevent parsing dates/blocks/ratios as spot strikes
_ASSET_PRICE_BOUNDS: dict[str, tuple[float, float]] = {
    "BTC": (5000.0, 1_000_000.0),
    "ETH": (100.0, 50_000.0),
    "SOL": (1.0, 5_000.0),
}


def parse_end_date_utc(raw_end_date: str | None) -> datetime | None:
    if not raw_end_date or not isinstance(raw_end_date, str):
        return None
    s = raw_end_date.strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s = f"{s}T23:59:59+00:00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _decode_price_groups(
    dollar_num: str | None,
    dollar_k: str | None,
    bare_token: str | None,
) -> float | None:
    if dollar_num is not None:
        raw = dollar_num.replace(",", "")
        try:
            val = float(raw)
        except ValueError:
            return None
        if dollar_k:
            val *= 1000.0
        return val

    if bare_token is not None:
        s = bare_token.strip().replace(",", "")
        mult = 1.0
        if s.lower().endswith("k"):
            mult = 1000.0
            s = s[:-1]
        try:
            return float(s) * mult
        except ValueError:
            return None
    return None


def _parse_single_dollar_str(token: str) -> float | None:
    m = _DOLLAR_PRICE_RE.search(token)
    if not m:
        return None
    return _decode_price_groups(m.group(1), m.group(2), None)


def _extract_all_dollar_prices(text: str) -> list[float]:
    prices: list[float] = []
    for m in _DOLLAR_PRICE_RE.finditer(text):
        v = _decode_price_groups(m.group(1), m.group(2), None)
        if v is not None and v > 0:
            prices.append(v)
    return prices


def _format_strike_usd(val: float) -> str:
    if val >= 1000.0:
        if abs(val - round(val)) < 1e-6:
            return f"${val:,.0f}"
        return f"${val:,.2f}"
    if abs(val - round(val)) < 1e-6:
        return f"${val:.0f}"
    return f"${val:.2f}"


def format_strike_label(
    market_type: MarketType,
    strike_low: float,
    strike_high: float | None = None,
) -> str:
    if market_type == MarketType.EXPIRY_ABOVE:
        return f"> {_format_strike_usd(strike_low)}"
    if market_type == MarketType.EXPIRY_BELOW:
        return f"< {_format_strike_usd(strike_low)}"
    if market_type == MarketType.EXPIRY_RANGE and strike_high is not None:
        return f"{_format_strike_usd(strike_low)}–{_format_strike_usd(strike_high)}"
    if market_type == MarketType.ONE_TOUCH_UP:
        return f"↑ {_format_strike_usd(strike_low)}"
    if market_type == MarketType.ONE_TOUCH_DOWN:
        return f"↓ {_format_strike_usd(strike_low)}"
    return _format_strike_usd(strike_low)


def _price_in_sanity_bounds(asset: str, val: float) -> bool:
    lo, hi = _ASSET_PRICE_BOUNDS.get(asset, (1.0, 1e9))
    return lo <= val <= hi


def detect_single_asset(text: str, allowed_assets: tuple[str, ...] = ("BTC", "ETH", "SOL")) -> str | None:
    """Detect exactly one supported crypto asset. Returns None if 0 or 2+ assets appear."""
    matched: list[str] = []
    for asset, pattern in _ASSET_PATTERNS:
        if pattern.search(text):
            matched.append(asset)
    if len(matched) != 1:
        return None
    if matched[0] not in allowed_assets:
        return None
    return matched[0]


def check_already_touched(
    parsed: ParsedCryptoMarket,
    spot_price: float,
    buffer_pct: float = 0.0025,
) -> tuple[bool, str]:
    """Check whether a ONE_TOUCH barrier is already breached or within `buffer_pct` of current spot."""
    if spot_price <= 0.0:
        return True, "invalid_spot"

    if parsed.market_type == MarketType.ONE_TOUCH_UP:
        threshold = parsed.strike_low * (1.0 - buffer_pct)
        if spot_price >= threshold:
            return (
                True,
                f"spot={spot_price:.2f} >= barrier_up={parsed.strike_low:.2f}*(1-{buffer_pct:.4f})",
            )
    elif parsed.market_type == MarketType.ONE_TOUCH_DOWN:
        threshold = parsed.strike_low * (1.0 + buffer_pct)
        if spot_price <= threshold:
            return (
                True,
                f"spot={spot_price:.2f} <= barrier_down={parsed.strike_low:.2f}*(1+{buffer_pct:.4f})",
            )
    return False, "ok"


def parse_crypto_market(
    *,
    question: str,
    end_date_raw: str | None,
    event_title: str = "",
    slug: str = "",
    group_item_title: str = "",
    now_utc: datetime | None = None,
    min_hours_to_expiry: float = 6.0,
    max_days_to_expiry: float = 14.0,
    allowed_assets: tuple[str, ...] = ("BTC", "ETH", "SOL"),
) -> ParseOutcome:
    """Strictly parse a Polymarket crypto market into one of 4 option-equivalent structures.

    Never guesses on ambiguous phrasing. Rejects short-term scalping/Up-or-Down markets,
    out-of-horizon markets, cross-pairs, dominance/ETF/difficulty markets, and race markets.
    """
    q = (question or "").strip()
    ev = (event_title or "").strip()
    sl = (slug or "").strip()
    grp = (group_item_title or "").strip()
    combined_meta = f"{q} {ev} {sl}"

    # 1. Hard reject Up or Down / 5m / 15m / 1h / 4h before anything else
    if _SHORT_TERM_RE.search(combined_meta):
        return ParseOutcome(False, "SKIP_SHORT_TERM", "short_term_or_up_down_pattern")

    # 2. Exact endDate & horizon checks
    end_dt = parse_end_date_utc(end_date_raw)
    if end_dt is None:
        return ParseOutcome(False, "SKIP_HORIZON", "missing_or_invalid_end_date")

    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    hours_to_expiry = (end_dt - ref).total_seconds() / 3600.0
    if hours_to_expiry <= 0.0:
        return ParseOutcome(False, "SKIP_SHORT_TERM", f"already_expired ({hours_to_expiry:.2f}h)")
    if hours_to_expiry < float(min_hours_to_expiry):
        return ParseOutcome(
            False,
            "SKIP_SHORT_TERM",
            f"hours_to_expiry={hours_to_expiry:.2f}h < min={min_hours_to_expiry:g}h",
        )
    max_hours = float(max_days_to_expiry) * 24.0
    if hours_to_expiry > max_hours:
        return ParseOutcome(
            False,
            "SKIP_HORIZON",
            f"days_to_expiry={hours_to_expiry / 24.0:.2f}d > max={max_days_to_expiry:g}d",
        )

    # 3. Reject forbidden non-price / cross-pair / dominance / ETF topics
    if _FORBIDDEN_TOPIC_RE.search(q) or _FORBIDDEN_TOPIC_RE.search(ev):
        return ParseOutcome(False, "SKIP_PARSE", "non_spot_price_topic")

    # Reject percentage targets
    if "%" in q or "%" in grp:
        return ParseOutcome(False, "SKIP_PARSE", "percentage_market")

    # Reject inverted negations
    if _NEGATION_RE.search(q):
        return ParseOutcome(False, "SKIP_PARSE", "negated_condition")

    # 4. Identify single unambiguous asset (prefer question, fallback to event title if question has no other asset)
    asset = detect_single_asset(q, allowed_assets=allowed_assets)
    if asset is None:
        # Check if multiple assets appeared in question (e.g. BTC vs ETH)
        if sum(1 for _, pat in _ASSET_PATTERNS if pat.search(q)) >= 2:
            return ParseOutcome(False, "SKIP_PARSE", "multi_asset_question")
        asset = detect_single_asset(ev, allowed_assets=allowed_assets)
    if asset is None:
        return ParseOutcome(False, "SKIP_PARSE", "unsupported_or_ambiguous_asset")

    # Also ensure event title doesn't introduce a second crypto asset (cross-pair)
    if sum(1 for _, pat in _ASSET_PATTERNS if pat.search(ev)) >= 2:
        return ParseOutcome(False, "SKIP_PARSE", "multi_asset_event")

    dollar_prices = _extract_all_dollar_prices(q)

    # 5. Match EXPIRY_RANGE first ("between $K1 and $K2" or "$K1–$K2")
    m_between = _RANGE_BETWEEN_RE.search(q)
    m_dash = _RANGE_DASH_RE.search(q) if m_between is None else None
    if m_between is not None or m_dash is not None:
        if _ANY_TOUCH_VERB_RE.search(q):
            return ParseOutcome(False, "SKIP_PARSE", "ambiguous_range_with_touch_verb")
        if m_between is not None:
            k1 = _decode_price_groups(m_between.group(1), m_between.group(2), m_between.group(3))
            k2 = _decode_price_groups(m_between.group(4), m_between.group(5), m_between.group(6))
        else:
            assert m_dash is not None
            k1 = _parse_single_dollar_str(m_dash.group(1))
            k2 = _parse_single_dollar_str(m_dash.group(2))

        if k1 is None or k2 is None or k1 <= 0 or k2 <= 0 or k1 >= k2:
            return ParseOutcome(False, "SKIP_PARSE", "invalid_range_bounds")
        if len(dollar_prices) > 2:
            return ParseOutcome(False, "SKIP_PARSE", "too_many_prices_in_range")
        if not (_price_in_sanity_bounds(asset, k1) and _price_in_sanity_bounds(asset, k2)):
            return ParseOutcome(False, "SKIP_PARSE", f"range_out_of_sanity_bounds ({k1}, {k2})")

        return ParseOutcome(
            True,
            None,
            "ok",
            ParsedCryptoMarket(
                asset=asset,
                market_type=MarketType.EXPIRY_RANGE,
                strike_low=k1,
                strike_high=k2,
                strike_label=format_strike_label(MarketType.EXPIRY_RANGE, k1, k2),
                end_date_utc=end_dt,
                hours_to_expiry=hours_to_expiry,
            ),
        )

    # For all remaining single-strike types, reject if question contains 2+ dollar strikes (race markets, etc.)
    if len(dollar_prices) >= 2:
        return ParseOutcome(False, "SKIP_PARSE", "multiple_strikes_in_single_market")

    # 6. Match ONE_TOUCH_DOWN and ONE_TOUCH_UP
    m_td = _TOUCH_DOWN_RE.search(q)
    m_tu = _TOUCH_UP_RE.search(q)

    # Reject conflict if both up and down touch verbs appear
    if m_td and m_tu:
        return ParseOutcome(False, "SKIP_PARSE", "conflicting_touch_directions")

    if m_td is not None:
        if grp.startswith("↑"):
            return ParseOutcome(False, "SKIP_PARSE", "group_arrow_mismatch_up_vs_down")
        barrier = _decode_price_groups(m_td.group(1), m_td.group(2), m_td.group(3))
        if barrier is None or not _price_in_sanity_bounds(asset, barrier):
            return ParseOutcome(False, "SKIP_PARSE", f"invalid_touch_down_barrier ({barrier})")
        return ParseOutcome(
            True,
            None,
            "ok",
            ParsedCryptoMarket(
                asset=asset,
                market_type=MarketType.ONE_TOUCH_DOWN,
                strike_low=barrier,
                strike_high=None,
                strike_label=format_strike_label(MarketType.ONE_TOUCH_DOWN, barrier),
                end_date_utc=end_dt,
                hours_to_expiry=hours_to_expiry,
            ),
        )

    if m_tu is not None:
        barrier = _decode_price_groups(m_tu.group(1), m_tu.group(2), m_tu.group(3))
        if barrier is None or not _price_in_sanity_bounds(asset, barrier):
            return ParseOutcome(False, "SKIP_PARSE", f"invalid_touch_up_barrier ({barrier})")
        # If Polymarket explicitly marks groupItemTitle with ↓ on a neutral "hit" question, honor DOWN
        mtype = MarketType.ONE_TOUCH_DOWN if grp.startswith("↓") else MarketType.ONE_TOUCH_UP
        return ParseOutcome(
            True,
            None,
            "ok",
            ParsedCryptoMarket(
                asset=asset,
                market_type=mtype,
                strike_low=barrier,
                strike_high=None,
                strike_label=format_strike_label(mtype, barrier),
                end_date_utc=end_dt,
                hours_to_expiry=hours_to_expiry,
            ),
        )

    # If a touch verb appeared anywhere else in question without matching our strict patterns, do not fall through to EXPIRY
    if _ANY_TOUCH_VERB_RE.search(q):
        return ParseOutcome(False, "SKIP_PARSE", "unparsed_touch_phrasing")

    # 7. Match EXPIRY_ABOVE and EXPIRY_BELOW
    m_above = _EXPIRY_ABOVE_RE.search(q)
    m_below = _EXPIRY_BELOW_RE.search(q)

    if m_above and m_below:
        return ParseOutcome(False, "SKIP_PARSE", "conflicting_above_and_below")

    if m_above is not None:
        strike = _decode_price_groups(m_above.group(1), m_above.group(2), m_above.group(3))
        if strike is None or not _price_in_sanity_bounds(asset, strike):
            return ParseOutcome(False, "SKIP_PARSE", f"invalid_above_strike ({strike})")
        return ParseOutcome(
            True,
            None,
            "ok",
            ParsedCryptoMarket(
                asset=asset,
                market_type=MarketType.EXPIRY_ABOVE,
                strike_low=strike,
                strike_high=None,
                strike_label=format_strike_label(MarketType.EXPIRY_ABOVE, strike),
                end_date_utc=end_dt,
                hours_to_expiry=hours_to_expiry,
            ),
        )

    if m_below is not None:
        strike = _decode_price_groups(m_below.group(1), m_below.group(2), m_below.group(3))
        if strike is None or not _price_in_sanity_bounds(asset, strike):
            return ParseOutcome(False, "SKIP_PARSE", f"invalid_below_strike ({strike})")
        return ParseOutcome(
            True,
            None,
            "ok",
            ParsedCryptoMarket(
                asset=asset,
                market_type=MarketType.EXPIRY_BELOW,
                strike_low=strike,
                strike_high=None,
                strike_label=format_strike_label(MarketType.EXPIRY_BELOW, strike),
                end_date_utc=end_dt,
                hours_to_expiry=hours_to_expiry,
            ),
        )

    return ParseOutcome(False, "SKIP_PARSE", "unrecognized_question_structure")
