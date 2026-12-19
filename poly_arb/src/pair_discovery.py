"""Pure-Python cross-market candidate pair grouping (zero LLM calls) for Detector B (`IMPLICATION_PAIR` / `MUTEX`)."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from .db import canonical_pair_key
from .orderbook import extract_fee_schedule
from .polymarket_api import parse_iso_utc, parse_json_list

_STOPWORDS = frozenset(
    {
        "will", "the", "be", "in", "on", "of", "to", "a", "an", "by", "or", "and", "for", "at",
        "is", "are", "was", "were", "before", "after", "during", "between", "from", "with", "as",
        "that", "this", "any", "has", "have", "had", "does", "do", "did", "more", "less", "than",
        "over", "under", "above", "below", "reach", "hit", "close", "end", "win", "make", "get",
        "yes", "no", "market", "markets", "price", "usd", "january", "february", "march", "april", "may",
        "june", "july", "august", "september", "october", "november", "december", "jan", "feb",
        "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "2025", "2026",
        "2027", "2028", "next", "first", "last", "new", "year", "month", "week", "day",
        "what", "who", "which", "how", "when", "where", "exact", "score", "both", "teams",
        "anytime", "touchdown", "high", "low", "average", "total", "points", "goals",
    }
)

_ENTITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("btc", re.compile(r"\b(?:bitcoin|btc)\b", re.IGNORECASE)),
    ("eth", re.compile(r"\b(?:ethereum|eth)\b", re.IGNORECASE)),
    ("sol", re.compile(r"\b(?:solana|sol)\b", re.IGNORECASE)),
    ("xrp", re.compile(r"\b(?:xrp|ripple)\b", re.IGNORECASE)),
    ("fed", re.compile(r"\b(?:fed|fomc|federal reserve|rate cut|rate hike|interest rate)\b", re.IGNORECASE)),
    ("cpi", re.compile(r"\b(?:cpi|inflation|pce)\b", re.IGNORECASE)),
    ("trump", re.compile(r"\b(?:trump|donald trump)\b", re.IGNORECASE)),
    ("putin", re.compile(r"\b(?:putin|russia|ukraine|ceasefire)\b", re.IGNORECASE)),
    ("china", re.compile(r"\b(?:china|taiwan|xi jinping|tariff)\b", re.IGNORECASE)),
    ("iran", re.compile(r"\b(?:iran|israel|gaza|hamas|hezbollah)\b", re.IGNORECASE)),
    ("nvda", re.compile(r"\b(?:nvidia|nvda)\b", re.IGNORECASE)),
    ("tsla", re.compile(r"\b(?:tesla|tsla|elon musk|spacex)\b", re.IGNORECASE)),
    ("aapl", re.compile(r"\b(?:apple|aapl)\b", re.IGNORECASE)),
    ("openai", re.compile(r"\b(?:openai|chatgpt|anthropic|claude|gemini|deepseek)\b", re.IGNORECASE)),
    ("gold", re.compile(r"\b(?:gold|xau)\b", re.IGNORECASE)),
    ("oil", re.compile(r"\b(?:crude oil|wti|brent|oil price)\b", re.IGNORECASE)),
    ("sp500", re.compile(r"\b(?:s&p\s*500|spx|spy|nasdaq|qqq)\b", re.IGNORECASE)),
)

_TOKEN_RE = re.compile(r"[a-z]{3,}")
_NUMBER_RE = re.compile(r"\$?\d[\d,]*(?:\.\d+)?\s*(?:k|m|b|%|bps)?", re.IGNORECASE)
_PROPER_PHRASE_RE = re.compile(r"\b[A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,}){0,2}\b")
_RANGE_BUCKET_RE = re.compile(
    r"(?<!december\s)(?<!january\s)(?<!november\s)(?<!february\s)"
    r"(?:\b\d[\d,]*(?:\.\d+)?\s*[-–]\s*\d[\d,]*(?:\.\d+)?\s*(?:tweets|posts|bps|%|k|m|b|degrees|°)?\b"
    r"|\bbetween\s+\$?\d)",
    re.IGNORECASE,
)
_DATE_RANGE_RE = re.compile(
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2}\s*[-–]\s*\d{1,2}\b",
    re.IGNORECASE,
)
_DIR_UP_RE = re.compile(
    r"\b(?:above|over|reach|exceed|surpass|higher than|at least|more than|hit\s*\(high\)|top)\b|>=|>",
    re.IGNORECASE,
)
_DIR_DOWN_RE = re.compile(
    r"\b(?:below|under|dip|drop|fall|lower than|at most|less than|hit\s*\(low\)|bottom)\b|<=|<",
    re.IGNORECASE,
)
_STAGE_OR_DEADLINE_RE = re.compile(
    r"\b(?:by|before|final|finals|championship|super bowl|world cup|playoffs|conference|division|win|qualify|nomination|elected|ceasefire|cut|hike)\b",
    re.IGNORECASE,
)


def _detect_direction(question: str) -> str:
    up = bool(_DIR_UP_RE.search(question))
    dn = bool(_DIR_DOWN_RE.search(question))
    if up and not dn:
        return "UP"
    if dn and not up:
        return "DOWN"
    return "NEUTRAL"


def _is_range_bucket_question(question: str) -> bool:
    cleaned = _DATE_RANGE_RE.sub(" ", question)
    return bool(_RANGE_BUCKET_RE.search(cleaned))


def _extract_numeric_tokens(question: str) -> frozenset[str]:
    cleaned = _DATE_RANGE_RE.sub(" ", question)
    cleaned = re.sub(r"\b20\d{2}\b", " ", cleaned)
    cleaned = re.sub(
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2}\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    nums: set[str] = set()
    for m in _NUMBER_RE.finditer(cleaned):
        val = m.group(0).strip().lower().replace(",", "").replace("$", "")
        if val:
            nums.add(val)
    return frozenset(nums)


@dataclass(slots=True)
class EligibleMarket:
    condition_id: str
    event_slug: str
    event_title: str
    question: str
    description: str
    end_date: str
    days_to_expiry: float
    yes_token_id: str
    no_token_id: str
    gamma_yes_price: float
    gamma_no_price: float
    liquidity_usd: float
    fee_rate: float
    fee_exponent: float
    is_negrisk: bool
    tags: tuple[str, ...]
    entities: frozenset[str]
    stem_tokens: frozenset[str]
    has_number: bool
    direction: str = "NEUTRAL"
    is_range_bucket: bool = False
    numeric_tokens: frozenset[str] = frozenset()


@dataclass(slots=True)
class CandidatePair:
    pair_key: str
    market_a: EligibleMarket  # canonical: condition_id_a < condition_id_b
    market_b: EligibleMarket
    priority_score: float
    grouping_reason: str


def _extract_entities_and_stem(question: str, event_title: str, tags: Sequence[str]) -> tuple[frozenset[str], frozenset[str], bool]:
    blob = f"{question} {event_title}"
    entities: set[str] = set()
    for ent_key, rx in _ENTITY_PATTERNS:
        if rx.search(blob):
            entities.add(ent_key)

    # Extract capitalized proper nouns (excluding sentence-start "Will")
    for m in _PROPER_PHRASE_RE.finditer(blob):
        phrase = m.group(0).strip().lower()
        parts = [p for p in phrase.split() if p not in _STOPWORDS]
        if parts:
            entities.add("_".join(parts[:2]))

    # Remove numbers/dates to build normalized stem tokens
    has_number = bool(_NUMBER_RE.search(question))
    stripped = _NUMBER_RE.sub(" ", question.lower())
    stem = frozenset(tok for tok in _TOKEN_RE.findall(stripped) if tok not in _STOPWORDS)

    # Add informative non-generic tag slugs as secondary entities
    generic_tags = {"all", "featured", "trending", "popular", "breaking", "new", "polymarket"}
    for tag in tags:
        t = tag.strip().lower()
        if t and len(t) >= 3 and t not in generic_tags:
            entities.add(f"tag:{t}")

    return frozenset(entities), stem, has_number


def extract_eligible_markets(
    events: Sequence[dict[str, Any]],
    *,
    now_utc: datetime | None = None,
    min_liquidity_usd: float = 5000.0,
    min_hours_to_expiry: float = 1.0,
    max_days_to_expiry: float = 30.0,
    max_markets_per_event: int = 25,
    default_fee_rate: float = 0.01,
    default_fee_exponent: float = 1.0,
) -> list[EligibleMarket]:
    """Extract active binary Yes/No markets with liquidity >= $5,000 and expiry <= 30 days."""
    now = now_utc or datetime.now(timezone.utc)
    seen_cids: set[str] = set()
    markets_out: list[EligibleMarket] = []

    for ev in events:
        if not isinstance(ev, dict) or ev.get("closed") is True or ev.get("active") is False:
            continue
        ev_slug = str(ev.get("slug") or ev.get("id") or "").strip()
        ev_title = str(ev.get("title") or ev_slug).strip()
        ev_desc = str(ev.get("description") or "").strip()
        ev_end = ev.get("endDate") or ev.get("endDateIso")
        is_negrisk = bool(ev.get("negRisk") or ev.get("enableNegRisk"))
        tags = tuple(
            str(t.get("slug") or t.get("label") or "").strip().lower()
            for t in (ev.get("tags") or [])
            if isinstance(t, dict) and (t.get("slug") or t.get("label"))
        )

        raw_mkts = ev.get("markets")
        if not isinstance(raw_mkts, list):
            continue

        ev_eligible: list[EligibleMarket] = []
        for m in raw_mkts:
            if not isinstance(m, dict):
                continue
            if m.get("closed") is True or m.get("acceptingOrders") is False or m.get("enableOrderBook") is False:
                continue
            cid = str(m.get("conditionId") or "").strip()
            if not cid or cid.lower() in seen_cids:
                continue

            try:
                liq = float(m.get("liquidityNum") or m.get("liquidityClob") or m.get("liquidity") or 0.0)
            except (TypeError, ValueError):
                liq = 0.0
            if liq < min_liquidity_usd:
                continue

            outcomes = [str(o).strip().lower() for o in parse_json_list(m.get("outcomes"))]
            token_ids = [str(t).strip() for t in parse_json_list(m.get("clobTokenIds"))]
            raw_prices = parse_json_list(m.get("outcomePrices"))
            if len(outcomes) != 2 or "yes" not in outcomes or "no" not in outcomes:
                continue
            yes_idx = outcomes.index("yes")
            no_idx = outcomes.index("no")
            if max(yes_idx, no_idx) >= len(token_ids) or max(yes_idx, no_idx) >= len(raw_prices):
                continue
            try:
                yes_px = float(raw_prices[yes_idx])
                no_px = float(raw_prices[no_idx])
            except (TypeError, ValueError):
                continue
            if not (0.005 <= yes_px <= 0.995 and 0.005 <= no_px <= 0.995):
                continue

            m_end_raw = m.get("endDate") or m.get("endDateIso") or ev_end
            end_dt = parse_iso_utc(str(m_end_raw) if m_end_raw else None)
            if end_dt is None:
                continue
            sec_left = (end_dt - now).total_seconds()
            if sec_left < min_hours_to_expiry * 3600.0 or sec_left > max_days_to_expiry * 86400.0:
                continue

            question = str(m.get("question") or ev_title).strip()
            description = str(m.get("description") or ev_desc).strip()
            if not question:
                continue

            fee_rate, fee_exp = extract_fee_schedule(
                m,
                default_rate=default_fee_rate,
                default_exponent=default_fee_exponent,
            )
            entities, stem, has_num = _extract_entities_and_stem(question, ev_title, tags)
            if not entities and not stem:
                continue

            seen_cids.add(cid.lower())
            num_toks = _extract_numeric_tokens(question)
            ev_eligible.append(
                EligibleMarket(
                    condition_id=cid,
                    event_slug=ev_slug,
                    event_title=ev_title,
                    question=question,
                    description=description,
                    end_date=end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    days_to_expiry=round(sec_left / 86400.0, 4),
                    yes_token_id=token_ids[yes_idx],
                    no_token_id=token_ids[no_idx],
                    gamma_yes_price=yes_px,
                    gamma_no_price=no_px,
                    liquidity_usd=liq,
                    fee_rate=fee_rate,
                    fee_exponent=fee_exp,
                    is_negrisk=is_negrisk,
                    tags=tags,
                    entities=entities,
                    stem_tokens=stem,
                    has_number=bool(num_toks) or has_num,
                    direction=_detect_direction(question),
                    is_range_bucket=_is_range_bucket_question(question),
                    numeric_tokens=num_toks,
                )
            )

        # Keep top liquid sub-markets per event to avoid combinatorial blow-up on 300-prop sports events
        ev_eligible.sort(key=lambda x: x.liquidity_usd, reverse=True)
        markets_out.extend(ev_eligible[:max_markets_per_event])

    return markets_out


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _estimate_arb_proximity_bonus(ma: EligibleMarket, mb: EligibleMarket) -> float:
    """Higher bonus when Gamma prices are already close to or violating implication/mutex bounds."""
    # Implication A=>B cost ~ NO_A + YES_B; B=>A cost ~ NO_B + YES_A; MUTEX cost ~ NO_A + NO_B
    best_cost = min(
        ma.gamma_no_price + mb.gamma_yes_price,
        mb.gamma_no_price + ma.gamma_yes_price,
        ma.gamma_no_price + mb.gamma_no_price,
    )
    if best_cost <= 0.99:
        return 4.0
    if best_cost <= 1.02:
        return 2.5
    if best_cost <= 1.06:
        return 1.0
    return 0.0


def generate_candidate_pairs(
    markets: Sequence[EligibleMarket],
    *,
    cached_pair_keys: set[str],
    max_pairs: int = 30,
) -> list[CandidatePair]:
    """Group eligible markets into high-signal unverified candidate pairs without calling any LLM.

    Prioritizes:
    1. Non-NegRisk same-event threshold / date ladders (e.g. "BTC reach $110k" vs "$100k")
    2. Cross-event shared-entity pairs with strong stem overlap (e.g. different deadlines or tournament stages)
    3. Excludes any pair already cached in `arb_pairs` (`cached_pair_keys`).
    """
    by_event: dict[str, list[EligibleMarket]] = defaultdict(list)
    by_entity: dict[str, list[EligibleMarket]] = defaultdict(list)

    for m in markets:
        by_event[m.event_slug].append(m)
        for ent in m.entities:
            if not ent.startswith("tag:"):
                by_entity[ent].append(m)

    candidates_map: dict[str, CandidatePair] = {}

    def _consider(m1: EligibleMarket, m2: EligibleMarket, base_score: float, reason: str) -> None:
        if m1.condition_id.lower() == m2.condition_id.lower():
            return
        pkey = canonical_pair_key(m1.condition_id, m2.condition_id)
        if pkey in cached_pair_keys:
            return
        # Canonical ordering: A has lexicographically smaller condition_id
        if m1.condition_id.lower() <= m2.condition_id.lower():
            ma, mb = m1, m2
        else:
            ma, mb = m2, m1
        score = base_score + _estimate_arb_proximity_bonus(ma, mb)
        prev = candidates_map.get(pkey)
        if prev is None or score > prev.priority_score:
            candidates_map[pkey] = CandidatePair(
                pair_key=pkey,
                market_a=ma,
                market_b=mb,
                priority_score=round(score, 4),
                grouping_reason=reason,
            )

    # 1. Same-event pairs (non-NegRisk threshold/date ladders — highest implication density)
    for ev_slug, ev_mkts in by_event.items():
        if len(ev_mkts) < 2:
            continue
        if ev_mkts[0].is_negrisk:
            # NegRisk buckets are handled by Detector A; skip intra-event NegRisk pairs here
            continue
        ordered = sorted(ev_mkts, key=lambda x: x.gamma_yes_price)
        for i in range(len(ordered)):
            for j in range(i + 1, min(len(ordered), i + 5)):
                m1, m2 = ordered[i], ordered[j]
                if m1.is_range_bucket and m2.is_range_bucket:
                    continue
                jac = _jaccard(m1.stem_tokens, m2.stem_tokens)
                # Monotonic threshold ladder (e.g. BTC reach $80k vs $70k, B200 above $9.20 vs $9.00)
                if (
                    m1.numeric_tokens
                    and m2.numeric_tokens
                    and m1.direction != "NEUTRAL"
                    and m1.direction == m2.direction
                    and jac >= 0.65
                ):
                    _consider(m1, m2, 13.5 + jac * 2.5, f"same_event_threshold_ladder:{ev_slug[:36]}")
                elif (
                    m1.end_date != m2.end_date
                    and jac >= 0.65
                    and (_STAGE_OR_DEADLINE_RE.search(m1.question) or _STAGE_OR_DEADLINE_RE.search(m2.question))
                ):
                    # Same-event deadline ladder (e.g. "occur by Dec 20" vs "by Dec 31")
                    _consider(m1, m2, 12.5 + jac * 2.0, f"same_event_deadline_ladder:{ev_slug[:36]}")
                elif (
                    m1.has_number
                    and m2.has_number
                    and m1.direction == m2.direction
                    and jac >= 0.55
                ):
                    _consider(m1, m2, 9.0 + jac * 2.0, f"same_event_ladder:{ev_slug[:36]}")

    # 2. Cross-event pairs sharing core entity + strong threshold/deadline/stage affinity
    for ent, ent_mkts in by_entity.items():
        if len(ent_mkts) < 2:
            continue
        # Sample top-liquidity markets per event (<= 4 per event) so large entities like btc/eth work cleanly
        per_ev_bucket: dict[str, list[EligibleMarket]] = defaultdict(list)
        for m in ent_mkts:
            if not m.is_range_bucket:
                per_ev_bucket[m.event_slug].append(m)
        sampled: list[EligibleMarket] = []
        for ev_list in per_ev_bucket.values():
            ev_list.sort(key=lambda x: x.liquidity_usd, reverse=True)
            sampled.extend(ev_list[:4])
        sampled.sort(key=lambda x: x.liquidity_usd, reverse=True)
        top = sampled[:36]

        for i in range(len(top)):
            for j in range(i + 1, len(top)):
                m1, m2 = top[i], top[j]
                if m1.event_slug == m2.event_slug:
                    continue
                if m1.is_range_bucket or m2.is_range_bucket:
                    continue
                # Avoid cross-event NegRisk × NegRisk noise unless strong identical subject/stage
                if m1.is_negrisk and m2.is_negrisk and not (
                    _STAGE_OR_DEADLINE_RE.search(m1.question) and _STAGE_OR_DEADLINE_RE.search(m2.question)
                ):
                    continue

                jac = _jaccard(m1.stem_tokens, m2.stem_tokens)
                shared_nums = m1.numeric_tokens & m2.numeric_tokens
                shared_non_tag = {e for e in (m1.entities & m2.entities) if not e.startswith("tag:")}

                # Tier 1.5: Cross-event same-direction / same-threshold deadline ladder
                # (e.g. "BTC reach $60,000 Dec 14-20" vs "BTC reach $60,000 in December")
                if (
                    m1.direction != "NEUTRAL"
                    and m1.direction == m2.direction
                    and jac >= 0.45
                    and (bool(shared_nums) or (m1.numeric_tokens and m2.numeric_tokens))
                ):
                    bonus = 2.0 if shared_nums else 0.0
                    bonus += 1.0 if m1.end_date != m2.end_date else 0.0
                    _consider(m1, m2, 11.5 + jac * 2.5 + bonus, f"cross_event_ladder:{ent}")
                elif (
                    jac >= 0.45
                    and m1.end_date != m2.end_date
                    and (_STAGE_OR_DEADLINE_RE.search(m1.question) or _STAGE_OR_DEADLINE_RE.search(m2.question))
                ):
                    _consider(m1, m2, 9.5 + jac * 2.5, f"cross_event_deadline:{ent}")
                elif len(shared_non_tag) >= 2 and jac >= 0.35 and not (m1.is_negrisk and m2.is_negrisk):
                    _consider(m1, m2, 6.5 + jac * 3.0, f"cross_event_entity:{ent}")

    ranked = sorted(
        candidates_map.values(),
        key=lambda c: (c.priority_score, min(c.market_a.liquidity_usd, c.market_b.liquidity_usd)),
        reverse=True,
    )

    # Diversity caps so a single event ladder or event pair cannot monopolize all 30 Vertex AI calls
    limit = max(0, int(max_pairs))
    max_per_event_pair = 3 if limit >= 9 else limit
    max_per_single_event = 6 if limit >= 12 else limit
    selected: list[CandidatePair] = []
    ev_pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    single_ev_counts: dict[str, int] = defaultdict(int)

    for cand in ranked:
        if len(selected) >= limit:
            break
        ev_a = cand.market_a.event_slug
        ev_b = cand.market_b.event_slug
        ep_key = (ev_a, ev_b) if ev_a <= ev_b else (ev_b, ev_a)
        if ev_pair_counts[ep_key] >= max_per_event_pair:
            continue
        if single_ev_counts[ev_a] >= max_per_single_event or single_ev_counts[ev_b] >= max_per_single_event:
            continue
        selected.append(cand)
        ev_pair_counts[ep_key] += 1
        single_ev_counts[ev_a] += 1
        if ev_b != ev_a:
            single_ev_counts[ev_b] += 1

    return selected
