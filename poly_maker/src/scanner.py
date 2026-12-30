"""Auto-scanner for 5 calm Liquidity Rewards markets (3 Tier-A + 2 Tier-B) with 72h volatility audit."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

import httpx

from .config import MakerConfig, ScannerConfig
from .quoting import (
    BookCompetitionMetrics,
    EqualShareQuote,
    NormalizedOrderbook,
    RewardEstimate,
    compute_book_competition,
    compute_equal_share_quote,
    estimate_rewards_for_quote,
    normalize_max_spread_usd,
    normalize_tick_size,
    parse_orderbook,
)
from .risk import parse_iso_utc

logger = logging.getLogger("poly_maker.scanner")

CLOB_BASE = "https://clob.polymarket.com"
GAMMA_BASE = "https://gamma-api.polymarket.com"
DATA_API_BASE = "https://data-api.polymarket.com"

SPORTS_OR_SHORT_CRYPTO_RE = re.compile(
    r"\b("
    r"nfl|nba|nhl|mlb|mls|epl|ucl|ufc|mma|atp|wta|pga|ncaa|cfb|cbb|f1|nascar|boxing|"
    r"premier league|champions league|la liga|serie a|bundesliga|ligue 1|world cup|"
    r"super bowl|stanley cup|world series|counter-strike|cs2|dota|valorant|league of legends|esports|"
    r"spread:|o/u\s+\d|over/under|both teams to score|exact score|1st half|moneyline|"
    r"up or down|5m\b|15m\b|1h\b|4h\b|hourly|intraday|today|tomorrow|"
    r"bitcoin price on|ethereum price on|solana price on|xrp price on|"
    r"will .* win on 20\d\d-\d\d-\d\d"
    r")\b",
    re.IGNORECASE,
)

SHORT_CRYPTO_SLUG_RE = re.compile(
    r"(^|-)(btc|eth|sol|xrp|doge|bnb)-(updown|up-or-down|5m|15m|1h|4h|daily)|-(5m|15m|1h)-",
    re.IGNORECASE,
)

SPORTS_TAG_SET = frozenset(
    {
        "sports",
        "sport",
        "nfl",
        "nba",
        "nhl",
        "mlb",
        "soccer",
        "football",
        "basketball",
        "baseball",
        "hockey",
        "tennis",
        "golf",
        "ufc",
        "mma",
        "esports",
        "cricket",
        "rugby",
        "boxing",
        "motorsport",
        "f1",
        "college football",
        "college basketball",
    }
)


def is_excluded_sports_or_short_crypto(
    *,
    question: str,
    slug: str,
    event_slug: str = "",
    fee_type: str = "",
    tags: Sequence[str] = (),
) -> tuple[bool, str]:
    """Filter out all sports (including sports_fees_v3) and short-horizon crypto markets."""
    ft = (fee_type or "").strip().lower()
    if "sport" in ft:
        return True, f"fee_type:{ft}"
    for t in tags:
        tl = str(t or "").strip().lower()
        if tl in SPORTS_TAG_SET or "sport" in tl:
            return True, f"tag:{tl}"
    slug_blob = f"{slug} {event_slug}".lower()
    if SHORT_CRYPTO_SLUG_RE.search(slug_blob):
        return True, "short_crypto_slug"
    q_blob = f"{question} {slug_blob}"
    m = SPORTS_OR_SHORT_CRYPTO_RE.search(q_blob)
    if m:
        return True, f"pattern:{m.group(0).lower()}"
    if " vs. " in question.lower() or " vs " in question.lower():
        return True, "matchup_vs"
    return False, ""


def canonical_event_key(event_slug: str, neg_risk_market_id: str = "", fallback_slug: str = "") -> str:
    """Canonical event identifier to guarantee max 1 active slot per correlated event/cluster."""
    nrm = (neg_risk_market_id or "").strip().lower()
    if nrm:
        return f"nrm:{nrm}"
    slug = (event_slug or fallback_slug or "").strip().lower()
    slug = re.sub(r"-(more-markets|total-corners|corners|alt-lines)$", "", slug)
    return f"ev:{slug}" if slug else ""


def analyze_72h_volatility(
    points: Sequence[dict[str, Any]],
    *,
    now_utc: datetime,
    lookback_hours: int = 72,
) -> tuple[int, float, int]:
    """Compute (point_count, max_1h_jump_usd, jumps_ge_2c) over the last `lookback_hours` from hourly points."""
    cutoff_ts = now_utc.timestamp() - float(lookback_hours) * 3600.0
    parsed: list[tuple[float, float]] = []
    for pt in points:
        if not isinstance(pt, dict):
            continue
        raw_ts = pt.get("timestamp") if pt.get("timestamp") is not None else pt.get("t")
        raw_p = pt.get("price") if pt.get("price") is not None else pt.get("p")
        if raw_ts is None or raw_p is None:
            continue
        try:
            ts = float(raw_ts)
            if ts > 1e12:
                ts /= 1000.0
            px = float(raw_p)
        except (TypeError, ValueError):
            continue
        if ts >= cutoff_ts and 0.0 <= px <= 1.0:
            parsed.append((ts, px))

    parsed.sort(key=lambda x: x[0])
    if len(parsed) < 2:
        return len(parsed), 0.0, 0

    max_jump = 0.0
    jumps_2c = 0
    for i in range(1, len(parsed)):
        dt_sec = parsed[i][0] - parsed[i - 1][0]
        if dt_sec <= 0.0:
            continue
        jump = abs(parsed[i][1] - parsed[i - 1][1])
        if jump > max_jump:
            max_jump = jump
        if jump >= 0.020 - 1e-9:
            jumps_2c += 1

    return len(parsed), round(max_jump, 6), jumps_2c


@dataclass(slots=True)
class CandidateMarket:
    condition_id: str
    event_slug: str
    event_title: str
    event_key: str
    question: str
    yes_token_id: str
    no_token_id: str
    end_date: str
    dte_days: float
    neg_risk: bool
    neg_risk_market_id: str
    tick_size: float
    rewards_min_size: float
    rewards_max_spread: float
    daily_pool_usd: float
    volume_24h_usd: float
    one_day_price_change: float
    fee_type: str
    fee_rate: float
    fee_exponent: float
    book: NormalizedOrderbook
    comp: BookCompetitionMetrics
    quote: EqualShareQuote
    reward: RewardEstimate
    vol_points_72h: int = 0
    max_1h_jump_72h: float = 0.0
    jumps_ge_2c_72h: int = 0
    tier: str = ""  # TIER_A | TIER_B
    allocated_slot_capital_usd: float = 1000.0


class PolymarketMakerAPIClient:
    """Read-only HTTP client for Polymarket CLOB, Gamma, and Data API v2."""

    def __init__(self, *, timeout_sec: float = 20.0) -> None:
        self._timeout = timeout_sec
        self._client: httpx.AsyncClient | None = None
        self.http_429_count: int = 0
        self.http_5xx_count: int = 0

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                headers={"User-Agent": "poly_maker/1.0 (paper-shadow)"},
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("PolymarketMakerAPIClient not started")
        return self._client

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: Any = None,
        json_body: Any = None,
        retries: int = 3,
    ) -> Any:
        backoff = 0.8
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                resp = await self._http().request(method, url, params=params, json=json_body)
                if resp.status_code == 429:
                    self.http_429_count += 1
                    await asyncio.sleep(backoff)
                    backoff = min(8.0, backoff * 2.0)
                    continue
                if resp.status_code >= 500:
                    self.http_5xx_count += 1
                    await asyncio.sleep(backoff)
                    backoff = min(8.0, backoff * 2.0)
                    continue
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    await asyncio.sleep(backoff)
                    backoff = min(8.0, backoff * 2.0)
        raise RuntimeError(f"HTTP {method} {url} failed after {retries} attempts: {last_exc}")

    async def fetch_sampling_markets(self, *, max_pages: int = 12) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params = {"next_cursor": cursor} if cursor else None
            payload = await self._request_json("GET", f"{CLOB_BASE}/sampling-markets", params=params)
            if isinstance(payload, dict):
                rows = payload.get("data") or []
                out.extend(r for r in rows if isinstance(r, dict))
                nxt = str(payload.get("next_cursor") or "").strip()
                if not nxt or nxt == "LTE=" or nxt == cursor:
                    break
                cursor = nxt
            elif isinstance(payload, list):
                out.extend(r for r in payload if isinstance(r, dict))
                break
            else:
                break
        return out

    async def fetch_gamma_markets_by_conditions(self, condition_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Batch-fetch Gamma metadata using repeated `condition_ids=` query params."""
        out: dict[str, dict[str, Any]] = {}
        cids = [c for c in dict.fromkeys(condition_ids) if c]
        chunk_size = 25
        for i in range(0, len(cids), chunk_size):
            chunk = cids[i : i + chunk_size]
            params = [("condition_ids", cid) for cid in chunk]
            try:
                rows = await self._request_json("GET", f"{GAMMA_BASE}/markets", params=params)
            except Exception as exc:
                logger.warning("Gamma batch fetch failed (chunk=%d): %s", len(chunk), exc)
                continue
            if isinstance(rows, list):
                for gm in rows:
                    if isinstance(gm, dict) and gm.get("conditionId"):
                        out[str(gm["conditionId"]).lower()] = gm
            if i + chunk_size < len(cids):
                await asyncio.sleep(0.12)
        return out

    async def fetch_orderbooks_batch(self, token_ids: Sequence[str]) -> dict[str, NormalizedOrderbook]:
        """Batch-fetch deduplicated L2 orderbooks via `POST /books` (bids[-1]=best_bid, asks[-1]=best_ask)."""
        out: dict[str, NormalizedOrderbook] = {}
        tids = [t for t in dict.fromkeys(token_ids) if t]
        chunk_size = 50
        for i in range(0, len(tids), chunk_size):
            chunk = tids[i : i + chunk_size]
            body = [{"token_id": tid} for tid in chunk]
            rows = await self._request_json("POST", f"{CLOB_BASE}/books", json_body=body)
            if isinstance(rows, list):
                for raw_b in rows:
                    nb = parse_orderbook(raw_b)
                    if nb is not None and nb.token_id:
                        out[nb.token_id] = nb
            if i + chunk_size < len(tids):
                await asyncio.sleep(0.10)
        return out

    async def fetch_prices_history_72h(self, token_id: str) -> list[dict[str, Any]]:
        """Fetch hourly price history strictly via `data-api.polymarket.com/v2/prices-history`."""
        payload = await self._request_json(
            "GET",
            f"{DATA_API_BASE}/v2/prices-history",
            params={"token_id": token_id, "interval": "1w", "bucket_seconds": 3600},
        )
        if isinstance(payload, dict):
            data = payload.get("data") or payload.get("history") or []
            return [p for p in data if isinstance(p, dict)]
        if isinstance(payload, list):
            return [p for p in payload if isinstance(p, dict)]
        return []


def _extract_yes_no_tokens(raw_market: dict[str, Any]) -> tuple[str, str, float]:
    tokens = raw_market.get("tokens")
    if not isinstance(tokens, list) or len(tokens) != 2:
        return "", "", 0.0
    yes_tok = ""
    no_tok = ""
    yes_px = 0.0
    for tk in tokens:
        if not isinstance(tk, dict):
            continue
        outc = str(tk.get("outcome") or "").strip().lower()
        tid = str(tk.get("token_id") or "").strip()
        try:
            px = float(tk.get("price") or 0.0)
        except (TypeError, ValueError):
            px = 0.0
        if outc == "yes":
            yes_tok = tid
            yes_px = px
        elif outc == "no":
            no_tok = tid
    # Non-Yes/No binary markets still map first token as YES-equivalent if unambiguous
    if not yes_tok or not no_tok:
        return "", "", 0.0
    return yes_tok, no_tok, yes_px


def _extract_daily_pool(raw_market: dict[str, Any]) -> float:
    rew = raw_market.get("rewards")
    if not isinstance(rew, dict):
        return 0.0
    rates = rew.get("rates")
    if not isinstance(rates, list):
        return 0.0
    total = 0.0
    for r in rates:
        if isinstance(r, dict):
            try:
                total += float(r.get("rewards_daily_rate") or 0.0)
            except (TypeError, ValueError):
                pass
    return round(total, 4)


def compute_dynamic_slot_capital(
    num_slots: int,
    *,
    available_cash_usd: float,
    max_slot_capital_usd: float = 1650.0,
) -> float:
    """Distribute `available_cash_usd` evenly across `num_slots` (capped at `max_slot_capital_usd`).

    Floors to cents so `num_slots * slot_cap <= available_cash_usd` strictly holds and any surplus
    remains safely idle in cash.
    """
    if num_slots <= 0 or available_cash_usd <= 0.0 or max_slot_capital_usd <= 0.0:
        return 0.0
    raw = min(float(max_slot_capital_usd), float(available_cash_usd) / float(num_slots))
    return round(math.floor(raw * 100.0 + 1e-9) / 100.0, 2)


def recompute_candidate_for_slot_capital(
    cand: CandidateMarket,
    slot_capital_usd: float,
    cfg: MakerConfig,
) -> tuple[EqualShareQuote, RewardEstimate]:
    """Recompute Equal-Share quote & self-diluted daily reward estimate for a given `slot_capital_usd`."""
    qc = cfg.quoting
    quote = compute_equal_share_quote(
        midpoint=cand.book.midpoint,
        max_spread_usd=cand.rewards_max_spread,
        tick_size=cand.tick_size,
        min_size=cand.rewards_min_size,
        slot_capital_usd=slot_capital_usd,
        offset_ratio=qc.spread_offset_ratio,
        unload_offset_ratio=qc.unload_offset_ratio,
        best_bid=cand.book.best_bid,
        best_ask=cand.book.best_ask,
        inventory_skew_cap_pct=cfg.risk.inventory_skew_cap_pct,
    )
    rew = estimate_rewards_for_quote(
        quote,
        book_comp=cand.comp,
        daily_pool_usd=cand.daily_pool_usd,
        max_spread_usd=cand.rewards_max_spread,
        min_size=cand.rewards_min_size,
        c_penalty=qc.single_sided_penalty_c,
        min_single_sided_mid=qc.single_sided_min_mid,
        max_single_sided_mid=qc.single_sided_max_mid,
    )
    return quote, rew


def select_maker_basket(
    *,
    audited_candidates: Sequence[CandidateMarket],
    existing_slots: Sequence[dict[str, Any]],
    cfg: MakerConfig,
    now_utc: datetime,
    available_cash_usd: float | None = None,
) -> tuple[list[CandidateMarket], list[dict[str, Any]], dict[str, int]]:
    """Select up to `total_slots` diversified slots (max 1 per event_slug) with anti-churn protection.

    In `tier_a_only=True` mode:
    - Strictly selects ONLY deep `TIER_A` markets (pool >= $150/d, comp >= $80k [priority >= $100k],
      72h max_1h <= 2.5c & jumps_ge_2c <= 1, mid in [0.15, 0.85], min_size <= 500 with N >= 1.25*min_size,
      est gross reward >= $1.00/day on allocated slot capital).
    - NEVER selects `TIER_B` and NEVER falls back to thin books if fewer than `total_slots` qualify.
    - Dynamically allocates `min(max_slot_capital_usd, available_cash_usd / K)` per slot; idle cash stays unallocated.

    Returns (final_selected, rotated_out_info, skip_counts).
    """
    sc: ScannerConfig = cfg.scanner
    by_cid = {c.condition_id: c for c in audited_candidates}
    skip_counts: dict[str, int] = {}

    def _bump(reason: str) -> None:
        skip_counts[reason] = skip_counts.get(reason, 0) + 1

    avail_cash = (
        float(available_cash_usd)
        if available_cash_usd is not None
        else float(cfg.initial_balance_usd)
    )
    avail_cash = max(0.0, avail_cash)

    if sc.tier_a_only:
        max_slots = max(1, min(int(cfg.total_slots), int(cfg.tier_a_slots or cfg.total_slots)))
        upper_cap = min(float(cfg.max_slot_capital_usd), avail_cash) if avail_cash > 0.0 else float(cfg.max_slot_capital_usd)
        safety_mult = max(1.0, float(sc.min_size_safety_mult))
        min_daily_est = max(float(sc.tier_a_min_est_daily_reward_usd), float(sc.rotate_min_est_daily_reward_usd))

        def _strict_tier_a_failure(c: CandidateMarket, *, is_existing: bool, slot_cap: float) -> str:
            if c.vol_points_72h < sc.vol_min_points:
                return "SKIP_VOL_INSUFFICIENT_HISTORY"
            if c.max_1h_jump_72h > sc.tier_a_max_1h_jump_usd + 1e-9 or c.jumps_ge_2c_72h > sc.tier_a_max_jumps_ge_2c:
                return "SKIP_VOL_72H"
            if c.daily_pool_usd < sc.tier_a_min_daily_pool_usd - 1e-9:
                return "SKIP_LOW_POOL"
            if c.comp.comp_usd_in_zone < sc.tier_a_min_comp_buffer_usd - 1e-9:
                return "SKIP_COMP_BUFFER_LT_80K"
            if not (sc.min_midpoint - 1e-9 <= c.book.midpoint <= sc.max_midpoint + 1e-9):
                return "SKIP_MIDPOINT_RANGE"
            if c.rewards_min_size <= 0.0 or c.rewards_min_size > sc.max_rewards_min_size + 1e-9:
                return "SKIP_MIN_SIZE_GT_MAX"
            if c.rewards_max_spread < sc.min_rewards_max_spread_usd - 1e-9:
                return "SKIP_NARROW_MAX_SPREAD"
            if c.book.spread > sc.max_live_spread_usd + 1e-9:
                return "SKIP_WIDE_SPREAD"
            if c.one_day_price_change > sc.max_one_day_price_change + 1e-9:
                return "SKIP_1D_PRICE_CHANGE"
            min_dte = sc.rotate_min_dte_days if is_existing else sc.min_dte_days
            if c.dte_days < min_dte - 1e-9:
                return "SKIP_DTE"
            q_cap, r_cap = recompute_candidate_for_slot_capital(c, slot_cap, cfg)
            if not q_cap.is_two_sided_eligible:
                return "SKIP_EQUAL_SHARE_MIN_SIZE"
            if min(q_cap.yes_shares, q_cap.no_shares) < c.rewards_min_size * safety_mult - 1e-9:
                return "SKIP_EQUAL_SHARE_MIN_SIZE_SAFETY"
            if r_cap.est_daily_usd < min_daily_est - 1e-9:
                return "SKIP_LOW_EST_REWARD"
            return ""

        tier_a_pool: list[CandidateMarket] = []
        existing_cids = {str(r.get("condition_id") or "") for r in existing_slots}
        for c in audited_candidates:
            fail_reason = _strict_tier_a_failure(
                c, is_existing=(c.condition_id in existing_cids), slot_cap=upper_cap
            )
            if fail_reason:
                _bump(fail_reason)
                continue
            q_up, r_up = recompute_candidate_for_slot_capital(c, upper_cap, cfg)
            c.quote = q_up
            c.reward = r_up
            c.tier = "TIER_A"
            tier_a_pool.append(c)

        # Priority: comp_buffer >= $100k first, then highest est_daily_reward_usd, then calmest 72h vol
        tier_a_pool.sort(
            key=lambda c: (
                0 if c.comp.comp_usd_in_zone >= sc.tier_a_preferred_comp_buffer_usd - 1e-9 else 1,
                -c.reward.est_daily_usd,
                c.max_1h_jump_72h,
                -c.comp.comp_usd_in_zone,
            )
        )

        selected: list[CandidateMarket] = []
        inventory_cids: set[str] = set()
        used_events: set[str] = set()
        used_cids: set[str] = set()
        rotated_out: list[dict[str, Any]] = []

        # 1. Anti-churn: retain existing slots ONLY if they pass strict TIER_A (or currently hold inventory)
        for ex in sorted(existing_slots, key=lambda r: int(r.get("slot_index", 0))):
            cid = str(ex.get("condition_id") or "")
            cand = by_cid.get(cid)
            has_inventory = (
                float(ex.get("inv_yes_shares") or 0.0) > 1e-4 or float(ex.get("inv_no_shares") or 0.0) > 1e-4
            )
            if cand is None:
                if not has_inventory:
                    rotated_out.append(
                        {"condition_id": cid, "question": ex.get("question", ""), "reason": "tier_a_only_evict:disappeared_or_filtered"}
                    )
                continue

            fail_reason = _strict_tier_a_failure(cand, is_existing=True, slot_cap=upper_cap)
            if fail_reason and not has_inventory:
                rotated_out.append(
                    {
                        "condition_id": cid,
                        "question": cand.question,
                        "reason": f"tier_a_only_evict:{fail_reason}(pool=${cand.daily_pool_usd:.0f},comp=${cand.comp.comp_usd_in_zone:.0f},max1h={cand.max_1h_jump_72h*100:.1f}c,j2c={cand.jumps_ge_2c_72h})",
                    }
                )
                continue

            if cand.event_key and cand.event_key in used_events and not has_inventory:
                rotated_out.append({"condition_id": cid, "question": cand.question, "reason": "duplicate_event_slug"})
                continue

            cand.tier = "TIER_A" if not fail_reason else str(ex.get("tier") or "TIER_A")
            selected.append(cand)
            used_cids.add(cand.condition_id)
            if has_inventory:
                inventory_cids.add(cand.condition_id)
            if cand.event_key:
                used_events.add(cand.event_key)

        # 2. Fill remaining slots strictly from tier_a_pool (NO Tier-B, NO thin-book fallback!)
        for cand in tier_a_pool:
            if len(selected) >= max_slots:
                break
            if cand.condition_id in used_cids:
                continue
            if cand.event_key and cand.event_key in used_events:
                _bump("SKIP_EVENT_CAP")
                continue
            cand.tier = "TIER_A"
            selected.append(cand)
            used_cids.add(cand.condition_id)
            if cand.event_key:
                used_events.add(cand.event_key)

        # 3. Dynamic slot capital allocation & final verification on ACTUAL allocated slot capital
        while selected:
            slot_cap = compute_dynamic_slot_capital(
                len(selected),
                available_cash_usd=avail_cash,
                max_slot_capital_usd=cfg.max_slot_capital_usd,
            )
            failing: list[tuple[float, str, CandidateMarket]] = []
            for cand in selected:
                q_act, r_act = recompute_candidate_for_slot_capital(cand, slot_cap, cfg)
                cand.quote = q_act
                cand.reward = r_act
                cand.allocated_slot_capital_usd = slot_cap
                if cand.condition_id in inventory_cids:
                    continue
                if not q_act.is_two_sided_eligible:
                    failing.append((r_act.est_daily_usd, "SKIP_EQUAL_SHARE_MIN_SIZE", cand))
                elif min(q_act.yes_shares, q_act.no_shares) < cand.rewards_min_size * safety_mult - 1e-9:
                    failing.append((r_act.est_daily_usd, "SKIP_EQUAL_SHARE_MIN_SIZE_SAFETY", cand))
                elif r_act.est_daily_usd < min_daily_est - 1e-9:
                    failing.append((r_act.est_daily_usd, "SKIP_LOW_EST_REWARD", cand))
            if not failing:
                break
            # Drop the single weakest failing market and re-allocate capital among the remaining slots
            failing.sort(key=lambda item: item[0])
            _, drop_reason, drop_cand = failing[0]
            selected.remove(drop_cand)
            _bump(drop_reason)
            if drop_cand.condition_id in existing_cids:
                rotated_out.append(
                    {
                        "condition_id": drop_cand.condition_id,
                        "question": drop_cand.question,
                        "reason": f"tier_a_only_evict:{drop_reason}(est=${drop_cand.reward.est_daily_usd:.2f}@${slot_cap:.0f})",
                    }
                )

        # Final deterministic ordering: $100k+ preferred first, then highest est_daily_reward_usd
        selected.sort(
            key=lambda c: (
                0 if c.comp.comp_usd_in_zone >= sc.tier_a_preferred_comp_buffer_usd - 1e-9 else 1,
                -c.reward.est_daily_usd,
                c.max_1h_jump_72h,
            )
        )
        return selected[:max_slots], rotated_out, skip_counts

    # Legacy dual-tier (Tier-A + Tier-B) path when tier_a_only=False
    tier_a_pool_leg: list[CandidateMarket] = []
    tier_b_pool_leg: list[CandidateMarket] = []

    for c in audited_candidates:
        if c.vol_points_72h < sc.vol_min_points:
            _bump("SKIP_VOL_INSUFFICIENT_HISTORY")
            continue
        if c.max_1h_jump_72h > sc.max_1h_jump_usd + 1e-9 or c.jumps_ge_2c_72h > sc.max_jumps_ge_2c:
            _bump("SKIP_VOL_72H")
            continue

        is_tier_a = (
            c.daily_pool_usd >= sc.tier_a_min_daily_pool_usd - 1e-9
            and c.comp.comp_usd_in_zone >= sc.tier_a_min_comp_buffer_usd - 1e-9
            and c.max_1h_jump_72h <= sc.tier_a_max_1h_jump_usd + 1e-9
            and c.jumps_ge_2c_72h <= sc.tier_a_max_jumps_ge_2c
            and c.reward.est_daily_usd >= sc.rotate_min_est_daily_reward_usd
        )
        is_tier_b = (
            sc.tier_b_min_daily_pool_usd - 1e-9 <= c.daily_pool_usd <= sc.tier_b_max_daily_pool_usd + 1e-9
            and sc.tier_b_min_comp_usd - 1e-9 <= c.comp.comp_usd_in_zone <= sc.tier_b_max_comp_usd + 1e-9
            and c.reward.est_daily_usd >= sc.tier_b_min_est_daily_reward_usd - 1e-9
        )
        if is_tier_a:
            c.tier = "TIER_A"
            tier_a_pool_leg.append(c)
        elif is_tier_b:
            c.tier = "TIER_B"
            tier_b_pool_leg.append(c)
        else:
            _bump("SKIP_TIER_CRITERIA")

    tier_a_pool_leg.sort(key=lambda c: (-c.reward.est_daily_usd, c.max_1h_jump_72h, -c.comp.comp_usd_in_zone))
    tier_b_pool_leg.sort(key=lambda c: (-c.reward.est_daily_usd, c.max_1h_jump_72h))

    selected_leg: list[CandidateMarket] = []
    used_events_leg: set[str] = set()
    used_cids_leg: set[str] = set()
    rotated_out_leg: list[dict[str, Any]] = []

    for ex in sorted(existing_slots, key=lambda r: int(r.get("slot_index", 0))):
        cid = str(ex.get("condition_id") or "")
        cand = by_cid.get(cid)
        has_inventory = (
            float(ex.get("inv_yes_shares") or 0.0) > 1e-4 or float(ex.get("inv_no_shares") or 0.0) > 1e-4
        )
        if cand is None:
            rotated_out_leg.append({"condition_id": cid, "question": ex.get("question", ""), "reason": "disappeared_or_filtered"})
            continue

        toxic_vol = (
            cand.vol_points_72h >= sc.vol_min_points
            and (cand.max_1h_jump_72h > sc.max_1h_jump_usd + 1e-9 or cand.jumps_ge_2c_72h > sc.max_jumps_ge_2c)
        )
        low_dte = cand.dte_days < sc.rotate_min_dte_days
        low_reward = cand.reward.est_daily_usd < sc.rotate_min_est_daily_reward_usd - 1e-9

        if (toxic_vol or low_dte or low_reward) and not has_inventory:
            reasons = []
            if toxic_vol:
                reasons.append(f"vol_72h(max={cand.max_1h_jump_72h*100:.1f}c,j2c={cand.jumps_ge_2c_72h})")
            if low_dte:
                reasons.append(f"dte={cand.dte_days:.1f}d<{sc.rotate_min_dte_days}d")
            if low_reward:
                reasons.append(f"est=${cand.reward.est_daily_usd:.2f}<${sc.rotate_min_est_daily_reward_usd:.2f}")
            rotated_out_leg.append({"condition_id": cid, "question": cand.question, "reason": ";".join(reasons)})
            continue

        if cand.event_key and cand.event_key in used_events_leg:
            rotated_out_leg.append({"condition_id": cid, "question": cand.question, "reason": "duplicate_event_slug"})
            continue

        if not cand.tier:
            cand.tier = str(ex.get("tier") or "TIER_A")
        cand.allocated_slot_capital_usd = float(cfg.slot_capital_usd)
        selected_leg.append(cand)
        used_cids_leg.add(cand.condition_id)
        if cand.event_key:
            used_events_leg.add(cand.event_key)

    def _try_add(pool: Sequence[CandidateMarket], target_tier: str, max_for_tier: int) -> None:
        cur_tier_cnt = sum(1 for s in selected_leg if s.tier == target_tier)
        for cand in pool:
            if len(selected_leg) >= cfg.total_slots or cur_tier_cnt >= max_for_tier:
                break
            if cand.condition_id in used_cids_leg:
                continue
            if cand.event_key and cand.event_key in used_events_leg:
                _bump("SKIP_EVENT_CAP")
                continue
            cand.tier = target_tier
            cand.allocated_slot_capital_usd = float(cfg.slot_capital_usd)
            selected_leg.append(cand)
            used_cids_leg.add(cand.condition_id)
            if cand.event_key:
                used_events_leg.add(cand.event_key)
            cur_tier_cnt += 1

    _try_add(tier_a_pool_leg, "TIER_A", cfg.tier_a_slots)
    _try_add(tier_b_pool_leg, "TIER_B", cfg.tier_b_slots)
    if len(selected_leg) < cfg.total_slots:
        _try_add(tier_a_pool_leg, "TIER_A", cfg.total_slots)
    if len(selected_leg) < cfg.total_slots:
        _try_add(tier_b_pool_leg, "TIER_B", cfg.total_slots)

    return selected_leg[: cfg.total_slots], rotated_out_leg, skip_counts


class MarketScanner:
    """End-to-end 6h scanner: /sampling-markets -> Gamma -> POST /books -> 72h /v2/prices-history -> Tier-A slots."""

    def __init__(self, *, cfg: MakerConfig, api: PolymarketMakerAPIClient) -> None:
        self.cfg = cfg
        self.api = api

    async def scan_and_select(
        self,
        *,
        existing_slots: Sequence[dict[str, Any]],
        now_utc: datetime,
        available_cash_usd: float | None = None,
    ) -> tuple[list[CandidateMarket], list[dict[str, Any]], dict[str, Any]]:
        sc = self.cfg.scanner
        qc = self.cfg.quoting
        skip_counts: dict[str, int] = {}

        def _bump(k: str) -> None:
            skip_counts[k] = skip_counts.get(k, 0) + 1

        avail_cash = (
            float(available_cash_usd)
            if available_cash_usd is not None
            else float(self.cfg.initial_balance_usd)
        )
        avail_cash = max(0.0, avail_cash)
        eval_slot_cap = (
            min(float(self.cfg.max_slot_capital_usd), avail_cash)
            if (sc.tier_a_only and avail_cash > 0.0)
            else float(self.cfg.slot_capital_usd)
        )
        safety_mult = max(1.0, float(sc.min_size_safety_mult)) if sc.tier_a_only else 1.0

        raw_markets = await self.api.fetch_sampling_markets(max_pages=sc.max_sampling_pages)
        existing_cids = {str(r.get("condition_id") or "") for r in existing_slots}
        min_pool_pre = sc.tier_a_min_daily_pool_usd if sc.tier_a_only else sc.tier_b_min_daily_pool_usd

        pre_filtered: list[dict[str, Any]] = []
        for m in raw_markets:
            cid = str(m.get("condition_id") or "").strip()
            if not cid:
                continue
            if not (m.get("active") and not m.get("closed") and not m.get("archived") and m.get("accepting_orders") and m.get("enable_order_book")):
                _bump("SKIP_INACTIVE")
                continue

            yes_tok, no_tok, yes_px = _extract_yes_no_tokens(m)
            if not yes_tok or not no_tok:
                _bump("SKIP_NOT_BINARY_YES_NO")
                continue

            daily_pool = _extract_daily_pool(m)
            if daily_pool < min_pool_pre - 1e-9 and cid not in existing_cids:
                _bump("SKIP_LOW_POOL")
                continue

            rew = m.get("rewards") if isinstance(m.get("rewards"), dict) else {}
            min_size = float(rew.get("min_size") or 0.0)
            max_spread = normalize_max_spread_usd(rew.get("max_spread"))
            if min_size <= 0.0 or min_size > sc.max_rewards_min_size + 1e-9:
                _bump("SKIP_MIN_SIZE_GT_MAX")
                continue
            if max_spread < sc.min_rewards_max_spread_usd - 1e-9:
                _bump("SKIP_NARROW_MAX_SPREAD")
                continue

            end_iso = str(m.get("end_date_iso") or "").strip()
            end_dt = parse_iso_utc(end_iso)
            if end_dt is None:
                _bump("SKIP_NO_END_DATE")
                continue
            dte_days = (end_dt - now_utc).total_seconds() / 86400.0
            min_dte = sc.rotate_min_dte_days if cid in existing_cids else sc.min_dte_days
            if dte_days < min_dte:
                _bump("SKIP_DTE")
                continue

            if yes_px > 0.0 and not (sc.min_midpoint - 0.04 <= yes_px <= sc.max_midpoint + 0.04):
                _bump("SKIP_EXTREME_PRICE")
                continue

            q_text = str(m.get("question") or "").strip()
            slug = str(m.get("market_slug") or "").strip()
            tags = [str(t) for t in (m.get("tags") or [])]
            excl, _ = is_excluded_sports_or_short_crypto(question=q_text, slug=slug, tags=tags)
            if excl:
                _bump("SKIP_SPORTS_OR_CRYPTO")
                continue

            pre_filtered.append(
                {
                    "condition_id": cid,
                    "question": q_text,
                    "market_slug": slug,
                    "yes_token_id": yes_tok,
                    "no_token_id": no_tok,
                    "end_date": end_iso,
                    "dte_days": dte_days,
                    "neg_risk": bool(m.get("neg_risk", False)),
                    "neg_risk_market_id": str(m.get("neg_risk_market_id") or "").strip(),
                    "tick_size": normalize_tick_size(m.get("minimum_tick_size")),
                    "rewards_min_size": min_size,
                    "rewards_max_spread": max_spread,
                    "daily_pool_usd": daily_pool,
                    "tags": tags,
                }
            )

        # Gamma enrichment for volume24hr, oneDayPriceChange, event_slug, feeSchedule
        gamma_map = await self.api.fetch_gamma_markets_by_conditions([x["condition_id"] for x in pre_filtered])

        gamma_passed: list[dict[str, Any]] = []
        for item in pre_filtered:
            cid = item["condition_id"]
            gm = gamma_map.get(cid.lower()) or {}
            events = gm.get("events") if isinstance(gm.get("events"), list) else []
            ev0 = events[0] if events and isinstance(events[0], dict) else {}
            event_slug = str(ev0.get("slug") or item["market_slug"] or "").strip()
            event_title = str(ev0.get("title") or "").strip()
            fee_type = str(gm.get("feeType") or "").strip()
            ev_tags = [str(t) for t in (ev0.get("tags") or [])] if isinstance(ev0.get("tags"), list) else []

            excl, _ = is_excluded_sports_or_short_crypto(
                question=item["question"],
                slug=item["market_slug"],
                event_slug=event_slug,
                fee_type=fee_type,
                tags=item["tags"] + ev_tags,
            )
            if excl:
                _bump("SKIP_SPORTS_OR_CRYPTO")
                continue

            if gm.get("endDate"):
                gm_end = parse_iso_utc(str(gm["endDate"]))
                if gm_end is not None:
                    item["end_date"] = str(gm["endDate"])
                    item["dte_days"] = (gm_end - now_utc).total_seconds() / 86400.0
                    min_dte = sc.rotate_min_dte_days if cid in existing_cids else sc.min_dte_days
                    if item["dte_days"] < min_dte:
                        _bump("SKIP_DTE")
                        continue

            vol24 = float(gm.get("volume24hr") or 0.0)
            chg1d = abs(float(gm.get("oneDayPriceChange") or 0.0))
            if vol24 < sc.min_volume_24h_usd and cid not in existing_cids:
                _bump("SKIP_LOW_VOLUME_24H")
                continue
            if chg1d > sc.max_one_day_price_change + 1e-9 and cid not in existing_cids:
                _bump("SKIP_1D_PRICE_CHANGE")
                continue

            fee_sched = gm.get("feeSchedule") if isinstance(gm.get("feeSchedule"), dict) else {}
            fee_rate = float(fee_sched.get("rate") or 0.0) if gm.get("feesEnabled") else 0.0
            fee_exp = float(fee_sched.get("exponent") or 1.0)

            nrm_id = str(ev0.get("negRiskMarketID") or item["neg_risk_market_id"] or "").strip()
            item.update(
                {
                    "event_slug": event_slug,
                    "event_title": event_title,
                    "event_key": canonical_event_key(event_slug, nrm_id, item["market_slug"]),
                    "neg_risk_market_id": nrm_id,
                    "volume_24h_usd": round(vol24, 2),
                    "one_day_price_change": round(chg1d, 6),
                    "fee_type": fee_type,
                    "fee_rate": fee_rate,
                    "fee_exponent": fee_exp,
                }
            )
            gamma_passed.append(item)

        # Fetch deduplicated L2 orderbooks via POST /books (YES tokens only!)
        books_map = await self.api.fetch_orderbooks_batch([x["yes_token_id"] for x in gamma_passed])

        min_daily_l2 = (
            max(float(sc.tier_a_min_est_daily_reward_usd), float(sc.rotate_min_est_daily_reward_usd))
            if sc.tier_a_only
            else float(sc.rotate_min_est_daily_reward_usd)
        )

        l2_passed: list[CandidateMarket] = []
        for item in gamma_passed:
            cid = item["condition_id"]
            book = books_map.get(item["yes_token_id"])
            if book is None:
                _bump("SKIP_EMPTY_BOOK")
                continue
            mid = book.midpoint
            if not (sc.min_midpoint - 1e-9 <= mid <= sc.max_midpoint + 1e-9):
                _bump("SKIP_MIDPOINT_RANGE")
                continue
            if book.spread > sc.max_live_spread_usd + 1e-9 and cid not in existing_cids:
                _bump("SKIP_WIDE_SPREAD")
                continue

            tick = book.tick_size or item["tick_size"]
            comp = compute_book_competition(
                book,
                max_spread_usd=item["rewards_max_spread"],
                min_size=item["rewards_min_size"],
                c_penalty=qc.single_sided_penalty_c,
                min_single_sided_mid=qc.single_sided_min_mid,
                max_single_sided_mid=qc.single_sided_max_mid,
            )
            if sc.tier_a_only and comp.comp_usd_in_zone < sc.tier_a_min_comp_buffer_usd - 1e-9 and cid not in existing_cids:
                _bump("SKIP_COMP_BUFFER_LT_80K")
                continue

            quote = compute_equal_share_quote(
                midpoint=mid,
                max_spread_usd=item["rewards_max_spread"],
                tick_size=tick,
                min_size=item["rewards_min_size"],
                slot_capital_usd=eval_slot_cap,
                offset_ratio=qc.spread_offset_ratio,
                unload_offset_ratio=qc.unload_offset_ratio,
                best_bid=book.best_bid,
                best_ask=book.best_ask,
                inventory_skew_cap_pct=self.cfg.risk.inventory_skew_cap_pct,
            )
            if not quote.is_two_sided_eligible:
                _bump("SKIP_EQUAL_SHARE_MIN_SIZE")
                continue
            if sc.tier_a_only and min(quote.yes_shares, quote.no_shares) < item["rewards_min_size"] * safety_mult - 1e-9 and cid not in existing_cids:
                _bump("SKIP_EQUAL_SHARE_MIN_SIZE_SAFETY")
                continue

            rew_est = estimate_rewards_for_quote(
                quote,
                book_comp=comp,
                daily_pool_usd=item["daily_pool_usd"],
                max_spread_usd=item["rewards_max_spread"],
                min_size=item["rewards_min_size"],
                c_penalty=qc.single_sided_penalty_c,
                min_single_sided_mid=qc.single_sided_min_mid,
                max_single_sided_mid=qc.single_sided_max_mid,
            )
            if rew_est.est_daily_usd < min_daily_l2 - 1e-9 and cid not in existing_cids:
                _bump("SKIP_LOW_EST_REWARD")
                continue

            l2_passed.append(
                CandidateMarket(
                    condition_id=cid,
                    event_slug=item["event_slug"],
                    event_title=item["event_title"],
                    event_key=item["event_key"],
                    question=item["question"],
                    yes_token_id=item["yes_token_id"],
                    no_token_id=item["no_token_id"],
                    end_date=item["end_date"],
                    dte_days=round(item["dte_days"], 2),
                    neg_risk=item["neg_risk"],
                    neg_risk_market_id=item["neg_risk_market_id"],
                    tick_size=tick,
                    rewards_min_size=item["rewards_min_size"],
                    rewards_max_spread=item["rewards_max_spread"],
                    daily_pool_usd=item["daily_pool_usd"],
                    volume_24h_usd=item["volume_24h_usd"],
                    one_day_price_change=item["one_day_price_change"],
                    fee_type=item["fee_type"],
                    fee_rate=item["fee_rate"],
                    fee_exponent=item["fee_exponent"],
                    book=book,
                    comp=comp,
                    quote=quote,
                    reward=rew_est,
                    allocated_slot_capital_usd=eval_slot_cap,
                )
            )

        # Build 72h volatility audit list (in tier_a_only mode, strictly deep Tier-A + existing slots)
        tier_a_cands = [
            c
            for c in l2_passed
            if c.daily_pool_usd >= sc.tier_a_min_daily_pool_usd - 1e-9
            and c.comp.comp_usd_in_zone >= sc.tier_a_min_comp_buffer_usd - 1e-9
        ]
        tier_a_cands.sort(
            key=lambda c: (
                0 if c.comp.comp_usd_in_zone >= sc.tier_a_preferred_comp_buffer_usd - 1e-9 else 1,
                -c.reward.est_daily_usd,
            )
        )

        audit_list: list[CandidateMarket] = []
        seen_audit: set[str] = set()
        if sc.tier_a_only:
            groups = (
                [c for c in l2_passed if c.condition_id in existing_cids],
                tier_a_cands[: sc.max_vol_audit_candidates],
            )
        else:
            tier_b_cands = [
                c
                for c in l2_passed
                if sc.tier_b_min_daily_pool_usd <= c.daily_pool_usd <= sc.tier_b_max_daily_pool_usd
                and sc.tier_b_min_comp_usd <= c.comp.comp_usd_in_zone <= sc.tier_b_max_comp_usd
                and c.reward.est_daily_usd >= sc.tier_b_min_est_daily_reward_usd
            ]
            tier_b_cands.sort(key=lambda c: -c.reward.est_daily_usd)
            half_limit = max(15, sc.max_vol_audit_candidates // 2)
            groups = (
                [c for c in l2_passed if c.condition_id in existing_cids],
                tier_a_cands[:half_limit],
                tier_b_cands[:half_limit],
                sorted(l2_passed, key=lambda c: -c.reward.est_daily_usd)[:15],
            )

        for group in groups:
            for c in group:
                if c.condition_id not in seen_audit:
                    seen_audit.add(c.condition_id)
                    audit_list.append(c)

        # Run 72h volatility audit strictly via data-api.polymarket.com/v2/prices-history
        sem = asyncio.Semaphore(6)

        async def _audit_one(cand: CandidateMarket) -> None:
            async with sem:
                try:
                    pts = await self.api.fetch_prices_history_72h(cand.yes_token_id)
                    cnt, max_j, j2c = analyze_72h_volatility(
                        pts, now_utc=now_utc, lookback_hours=sc.vol_lookback_hours
                    )
                    cand.vol_points_72h = cnt
                    cand.max_1h_jump_72h = max_j
                    cand.jumps_ge_2c_72h = j2c
                except Exception as exc:
                    logger.warning("72h prices-history failed for %s: %s", cand.question[:45], exc)
                    cand.vol_points_72h = 0

        await asyncio.gather(*(_audit_one(c) for c in audit_list))

        selected, rotated_out, sel_skips = select_maker_basket(
            audited_candidates=audit_list,
            existing_slots=existing_slots,
            cfg=self.cfg,
            now_utc=now_utc,
            available_cash_usd=avail_cash,
        )
        for k, v in sel_skips.items():
            skip_counts[k] = skip_counts.get(k, 0) + v

        allocated_cap = round(sum(float(c.allocated_slot_capital_usd) for c in selected), 2)
        idle_reserve = round(max(0.0, avail_cash - allocated_cap), 2)

        stats = {
            "scanned_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tier_a_only": bool(sc.tier_a_only),
            "sampling_markets_total": len(raw_markets),
            "pre_filtered": len(pre_filtered),
            "gamma_passed": len(gamma_passed),
            "l2_passed": len(l2_passed),
            "vol_audited": len(audit_list),
            "selected_count": len(selected),
            "tier_a_count": sum(1 for c in selected if c.tier == "TIER_A"),
            "tier_b_count": sum(1 for c in selected if c.tier == "TIER_B"),
            "allocated_capital_usd": allocated_cap,
            "idle_cash_reserve_usd": idle_reserve,
            "rotated_out": len(rotated_out),
            "est_total_daily_usd": round(sum(c.reward.est_daily_usd for c in selected), 2),
            "skips": skip_counts,
        }
        return selected, rotated_out, stats
