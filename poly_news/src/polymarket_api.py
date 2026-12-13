from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

import httpx

logger = logging.getLogger(__name__)

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"

_SPORTS_SLUG_PREFIXES = (
    "nba-", "nhl-", "nfl-", "mlb-", "cbb-", "cfb-", "ncaa-", "wnba-",
    "atp-", "wta-", "itf-", "utr-", "lal-", "epl-", "ucl-", "uel-",
    "mls-", "ufc-", "zuffa-", "cs2-", "dota2-", "lol-", "val-", "valorant-",
    "cod-", "r6-", "fifa-", "kbo-", "npb-", "ipl-", "serie-a-", "bundesliga-",
    "ligue-1-", "la-liga-", "boxing-", "pga-", "nascar-", "f1-", "ahl-", "khl-",
)

_EXCLUDED_SLUG_SUBSTRINGS = (
    "highest-temperature",
    "lowest-temperature",
    "up-or-down",
    "updown",
    "5-minute",
    "15-minute",
    "-5m-",
    "-15m-",
    "1h-up",
    "4h-up",
    "pgl-major",
    "dreamleague",
    "champions-league",
    "europa-league",
    "premier-league",
    "world-cup-match",
    "stanley-cup",
    "super-bowl",
)

_EXCLUDED_QUESTION_RE = re.compile(
    r"(?:\bvs\.?\b|\(BO[35]\)|\bGame\s+[1-7]\b|\bSpread:|\bO/U\s+\d|"
    r"\bExact\s+Score:|\bUp\s+or\s+Down\b|\b5\s*-?\s*min(?:ute)?\b|\b15\s*-?\s*min(?:ute)?\b|"
    r"Highest\s+temperature\s+in\b|Lowest\s+temperature\s+in\b|"
    r"\bwin\s+on\s+20\d{2}-\d{2}-\d{2}\b|\bCounter-Strike:|\bDota\s+2:|\bLeague\s+of\s+Legends:|\bUTR:)",
    re.IGNORECASE,
)

_EXCLUDED_EVENT_TAGS = {
    "sports",
    "esports",
    "games",
    "weather",
    "temperature",
    "basketball",
    "nba",
    "nfl",
    "nhl",
    "mlb",
    "soccer",
    "football",
    "tennis",
    "mma",
    "ufc",
    "boxing",
    "counter-strike-2",
    "dota-2",
    "league-of-legends",
    "valorant",
    "hockey",
    "baseball",
    "cricket",
    "golf",
    "horse-racing",
}


class PolymarketAPIError(RuntimeError):
    """Raised on critical network / 5xx / malformed errors from Polymarket APIs."""


@dataclass(slots=True)
class ActiveMarket:
    condition_id: str
    market_id: str
    slug: str
    event_slug: str
    event_title: str
    question: str
    description: str
    yes_token_id: str
    no_token_id: str
    yes_price: float
    no_price: float
    liquidity_usd: float
    volume_usd: float
    end_date: str = ""
    tags: list[str] = field(default_factory=list)


def parse_end_date_utc(raw_end_date: str | None) -> datetime | None:
    """Parse Polymarket Gamma endDate / end_date_iso into a UTC-aware datetime."""
    if not raw_end_date:
        return None
    s = str(raw_end_date).strip()
    if not s:
        return None
    # Date-only format YYYY-MM-DD -> end of UTC calendar day
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            dt = datetime.fromisoformat(f"{s}T23:59:59+00:00")
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def evaluate_market_horizon(
    end_date_raw: str | None,
    *,
    max_days: float = 30.0,
    now_utc: datetime | None = None,
) -> tuple[bool, float | None, str]:
    """Check whether a market resolves within (0, max_days] from now_utc.

    Returns (allowed, days_to_resolution, reason).
    Missing/unparseable end_date, expired markets, and markets beyond max_days are rejected.
    """
    end_dt = parse_end_date_utc(end_date_raw)
    if end_dt is None:
        return False, None, "missing_end_date"

    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    days = (end_dt - ref).total_seconds() / 86400.0
    days_r = round(days, 2)
    if days <= 0.0:
        return False, days_r, f"market_expired (days_to_resolution={days_r:.2f}, end_date={end_date_raw})"
    if days > float(max_days):
        return (
            False,
            days_r,
            f"days_to_resolution={days_r:.1f} > max={float(max_days):g}d (end_date={end_date_raw})",
        )
    return True, days_r, f"ok (days_to_resolution={days_r:.1f}d <= {float(max_days):g}d)"


def parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _extract_event_info(raw: Mapping[str, Any]) -> tuple[str, str, list[str]]:
    events = raw.get("events")
    if isinstance(events, list) and events:
        ev = events[0] if isinstance(events[0], Mapping) else {}
        ev_slug = str(ev.get("slug") or "")
        ev_title = str(ev.get("title") or "")
        raw_tags = ev.get("tags") or raw.get("tags") or []
        tags = []
        for t in raw_tags:
            if isinstance(t, Mapping):
                s = str(t.get("slug") or t.get("label") or "").strip().lower()
                if s:
                    tags.append(s)
            elif isinstance(t, str) and t.strip():
                tags.append(t.strip().lower())
        return ev_slug, ev_title, tags
    return str(raw.get("slug") or ""), "", []


def should_exclude_market(raw: Mapping[str, Any]) -> tuple[bool, str]:
    """Filter out sports matches, esports, daily weather markets, and 5m/15m crypto scalping."""
    if raw.get("closed") is True or raw.get("active") is False:
        return True, "not_active"

    if raw.get("sportsMarketType") or raw.get("gameStartTime"):
        return True, "sports_metadata"

    slug = str(raw.get("slug") or "").strip().lower()
    ev_slug, ev_title, tags = _extract_event_info(raw)
    ev_slug_l = ev_slug.lower()
    question = str(raw.get("question") or "").strip()

    for pref in _SPORTS_SLUG_PREFIXES:
        if slug.startswith(pref) or ev_slug_l.startswith(pref):
            return True, "sports_slug_prefix"

    combined_slug = f"{slug} {ev_slug_l}"
    for sub in _EXCLUDED_SLUG_SUBSTRINGS:
        if sub in combined_slug:
            return True, f"excluded_slug:{sub}"

    if _EXCLUDED_QUESTION_RE.search(question) or (ev_title and _EXCLUDED_QUESTION_RE.search(ev_title)):
        return True, "excluded_question_pattern"

    if any(t in _EXCLUDED_EVENT_TAGS for t in tags):
        return True, "excluded_event_tag"

    outcomes = [str(o).strip().lower() for o in parse_json_list(raw.get("outcomes"))]
    if outcomes != ["yes", "no"]:
        return True, "non_yes_no_outcomes"

    return False, ""


def parse_active_market(
    raw: Mapping[str, Any],
    *,
    min_liquidity_usd: float = 2000.0,
    min_volume_usd: float = 10000.0,
    min_yes_price: float = 0.06,
    max_yes_price: float = 0.94,
) -> ActiveMarket | None:
    excluded, _ = should_exclude_market(raw)
    if excluded:
        return None

    condition_id = str(raw.get("conditionId") or "").strip()
    if not condition_id:
        return None

    token_ids = [str(t).strip() for t in parse_json_list(raw.get("clobTokenIds"))]
    prices_raw = parse_json_list(raw.get("outcomePrices"))
    if len(token_ids) != 2 or len(prices_raw) != 2 or not token_ids[0] or not token_ids[1]:
        return None

    try:
        yes_price = float(prices_raw[0])
        no_price = float(prices_raw[1])
    except (TypeError, ValueError):
        return None

    if not (min_yes_price <= yes_price <= max_yes_price):
        return None

    try:
        liquidity_usd = float(raw.get("liquidityNum") or raw.get("liquidity") or 0.0)
    except (TypeError, ValueError):
        liquidity_usd = 0.0
    try:
        volume_usd = float(raw.get("volumeNum") or raw.get("volume") or 0.0)
    except (TypeError, ValueError):
        volume_usd = 0.0

    if liquidity_usd < min_liquidity_usd and volume_usd < min_volume_usd:
        return None

    question = str(raw.get("question") or "").strip()
    if not question:
        return None

    ev_slug, ev_title, tags = _extract_event_info(raw)
    return ActiveMarket(
        condition_id=condition_id,
        market_id=str(raw.get("id") or ""),
        slug=str(raw.get("slug") or ""),
        event_slug=ev_slug or str(raw.get("slug") or ""),
        event_title=ev_title,
        question=question,
        description=str(raw.get("description") or "").strip(),
        yes_token_id=token_ids[0],
        no_token_id=token_ids[1],
        yes_price=yes_price,
        no_price=no_price,
        liquidity_usd=liquidity_usd,
        volume_usd=volume_usd,
        end_date=str(raw.get("endDate") or raw.get("endDateIso") or raw.get("end_date_iso") or "").strip(),
        tags=tags,
    )


def parse_market_resolution(raw_market: Mapping[str, Any], side: str) -> float | None:
    """Determine binary settlement payout ($1.00 or $0.00) from a closed Gamma market.

    Gamma returns `outcomes` and `outcomePrices` as JSON-encoded strings.
    A market is settled only when `closed=True` and `outcomePrices` are binary
    (`["1", "0"]` or `["0", "1"]`).
    """
    if not raw_market or raw_market.get("closed") is not True:
        return None

    outcomes = [str(o).strip().upper() for o in parse_json_list(raw_market.get("outcomes"))]
    prices_raw = parse_json_list(raw_market.get("outcomePrices"))
    if len(outcomes) != 2 or len(prices_raw) != 2:
        return None

    try:
        prices = [float(p) for p in prices_raw]
    except (TypeError, ValueError):
        return None

    # Require settled binary prices (0/1 within tiny floating-point tolerance)
    is_binary = (
        (prices[0] >= 0.999 and prices[1] <= 0.001)
        or (prices[0] <= 0.001 and prices[1] >= 0.999)
    )
    if not is_binary:
        return None

    target = side.strip().upper()
    if target not in outcomes:
        return None

    idx = outcomes.index(target)
    return 1.0 if prices[idx] >= 0.999 else 0.0


class PolymarketClient:
    """Async client for Polymarket Gamma API, CLOB orderbook, and Geoblock check."""

    def __init__(self, timeout: float = 20.0, clob_concurrency: int = 8) -> None:
        self._timeout = timeout
        self._clob_sem = asyncio.Semaphore(max(1, clob_concurrency))
        self._client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
                headers={"User-Agent": "poly_news/1.0 (paper-simulator)"},
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("PolymarketClient not started. Call start() first.")
        return self._client

    async def _get_json(self, url: str, params: Mapping[str, Any] | None = None) -> Any:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self.client.get(url, params=params)
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_exc = PolymarketAPIError(f"HTTP {resp.status_code} for {url}: {resp.text[:200]}")
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPError as exc:
                last_exc = PolymarketAPIError(f"HTTP error for {url}: {exc}")
                await asyncio.sleep(0.8 * (attempt + 1))
            except ValueError as exc:
                raise PolymarketAPIError(f"Invalid JSON from {url}: {exc}") from exc
        raise last_exc or PolymarketAPIError(f"Request failed for {url}")

    async def check_geoblock(self) -> dict[str, Any]:
        try:
            data = await self._get_json(GEOBLOCK_URL)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.warning("Geoblock check failed: %s", exc)
        return {"blocked": True, "ip": "unknown", "country": "unknown", "region": ""}

    async def fetch_active_markets(
        self,
        *,
        max_markets: int = 2000,
        page_size: int = 100,
        min_liquidity_usd: float = 2000.0,
        min_volume_usd: float = 10000.0,
        min_yes_price: float = 0.06,
        max_yes_price: float = 0.94,
    ) -> list[ActiveMarket]:
        """Paginate active open Gamma markets (top by 24h volume + top by liquidity) and filter candidates."""
        markets_by_cid: dict[str, ActiveMarket] = {}
        # Gamma API caps `limit` at 100 per page
        limit = min(max(20, page_size), 100)
        per_order_cap = max(limit, max_markets // 2)

        for order_field in ("volume24hr", "liquidityNum"):
            fetched = 0
            offset = 0
            while fetched < per_order_cap:
                batch = await self._get_json(
                    f"{GAMMA_API_BASE}/markets",
                    params={
                        "active": "true",
                        "closed": "false",
                        "limit": limit,
                        "offset": offset,
                        "order": order_field,
                        "ascending": "false",
                    },
                )
                if not isinstance(batch, list) or not batch:
                    break

                fetched += len(batch)
                for raw in batch:
                    if not isinstance(raw, Mapping):
                        continue
                    mkt = parse_active_market(
                        raw,
                        min_liquidity_usd=min_liquidity_usd,
                        min_volume_usd=min_volume_usd,
                        min_yes_price=min_yes_price,
                        max_yes_price=max_yes_price,
                    )
                    if mkt is not None and mkt.condition_id not in markets_by_cid:
                        markets_by_cid[mkt.condition_id] = mkt

                offset += len(batch)
                if len(batch) < 20:
                    break

        return list(markets_by_cid.values())

    async def fetch_closed_markets_by_condition_ids(
        self,
        condition_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        """Query Gamma API with `closed=true` for open positions to detect settlements."""
        unique_cids = list(dict.fromkeys(c for c in condition_ids if c))
        if not unique_cids:
            return {}

        result: dict[str, dict[str, Any]] = {}
        # Query in small batches to keep URL length safe
        batch_size = 20
        for i in range(0, len(unique_cids), batch_size):
            chunk = unique_cids[i : i + batch_size]
            params: list[tuple[str, str]] = [("closed", "true"), ("limit", str(len(chunk) + 5))]
            for cid in chunk:
                params.append(("condition_ids", cid))
            try:
                resp = await self.client.get(f"{GAMMA_API_BASE}/markets", params=params)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        for item in data:
                            if isinstance(item, dict) and item.get("conditionId"):
                                result[str(item["conditionId"])] = item
                else:
                    logger.warning("Gamma closed markets batch HTTP %s", resp.status_code)
            except Exception as exc:
                logger.warning("Gamma closed markets batch error: %s", exc)
        return result

    async def get_orderbook(self, token_id: str) -> dict[str, Any]:
        async with self._clob_sem:
            data = await self._get_json(f"{CLOB_API_BASE}/book", params={"token_id": token_id})
            if not isinstance(data, dict):
                raise PolymarketAPIError(f"Malformed CLOB /book response for token {token_id}")
            return data
