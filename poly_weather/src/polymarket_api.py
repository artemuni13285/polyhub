from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Sequence

import httpx

from .buckets import TempBucket, parse_bucket_label, validate_bucket_partition
from .stations import Station, StationRegistry

logger = logging.getLogger(__name__)

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"

_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_HIGHEST_TITLE_RE = re.compile(
    r"^Highest\s+temperature\s+in\s+(.+?)\s+on\s+([A-Za-z]+)\s+(\d{1,2})(?:,\s*(\d{4}))?\??$",
    re.IGNORECASE,
)
_SLUG_DATE_RE = re.compile(r"-on-([a-z]+)-(\d{1,2})-(\d{4})$", re.IGNORECASE)


class PolymarketAPIError(RuntimeError):
    """Raised on critical network / 5xx / malformed response errors from Polymarket APIs."""


@dataclass(slots=True)
class BucketMarket:
    condition_id: str
    bucket: TempBucket
    question: str
    yes_token_id: str
    no_token_id: str
    gamma_yes_price: float | None
    gamma_no_price: float | None
    order_min_size: float


@dataclass(slots=True)
class TemperatureEvent:
    event_slug: str
    title: str
    city: str
    station: Station
    target_date: date
    horizon_days: int
    hours_to_day_end: float
    markets: list[BucketMarket]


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


def parse_event_city_and_date(
    title: str,
    slug: str,
    end_date_iso: str | None = None,
) -> tuple[str, date] | None:
    """Parse city name and exact target calendar date from a Highest Temperature event."""
    m_title = _HIGHEST_TITLE_RE.match((title or "").strip())
    if not m_title:
        return None

    city_name = m_title.group(1).strip()

    # Prefer exact year from slug: highest-temperature-in-<city>-on-<month>-<day>-<year>
    m_slug = _SLUG_DATE_RE.search((slug or "").strip())
    if m_slug:
        mon = _MONTHS.get(m_slug.group(1).lower())
        if mon:
            try:
                return city_name, date(int(m_slug.group(3)), mon, int(m_slug.group(2)))
            except ValueError:
                return None

    # Fallback to title month/day + endDate year
    mon = _MONTHS.get(m_title.group(2).lower())
    if not mon:
        return None
    day = int(m_title.group(3))
    year: int | None = int(m_title.group(4)) if m_title.group(4) else None
    if year is None and end_date_iso:
        try:
            year = datetime.fromisoformat(end_date_iso.replace("Z", "+00:00")).year
        except ValueError:
            year = None
    if year is None:
        return None
    try:
        return city_name, date(year, mon, day)
    except ValueError:
        return None


def parse_market_resolution(
    market: dict[str, Any],
    token_id: str,
    side: str = "",
) -> tuple[bool, float | None, str]:
    """Determine if a Gamma weather market is closed and definitively settled ($1.00 or $0.00).

    Verified live on resolved Polymarket temperature markets:
      - `closed` is True
      - `umaResolutionStatus` may be None on daily temperature markets
      - `outcomes` is JSON string '["Yes", "No"]'
      - `outcomePrices` is JSON string '["1", "0"]' or '["0", "1"]'
      - `clobTokenIds` is JSON string '["<yes_tid>", "<no_tid>"]'
    """
    if not market.get("closed"):
        return False, None, "market_open"

    raw_prices = parse_json_list(market.get("outcomePrices"))
    token_ids = [str(t) for t in parse_json_list(market.get("clobTokenIds"))]
    outcomes = [str(o) for o in parse_json_list(market.get("outcomes"))]

    if len(raw_prices) < 2:
        return False, None, "missing_outcome_prices"

    try:
        prices = [float(p) for p in raw_prices]
    except (TypeError, ValueError):
        return False, None, "invalid_outcome_prices"

    idx: int | None = None
    if token_id and token_id in token_ids:
        idx = token_ids.index(token_id)
    elif side:
        side_low = side.strip().lower()
        for i, name in enumerate(outcomes):
            if name.strip().lower() == side_low:
                idx = i
                break

    if idx is None or idx >= len(prices):
        return False, None, "token_not_found_in_market"

    is_binary_settled = (
        all((p >= 0.999 or p <= 0.001) for p in prices)
        and any(p >= 0.999 for p in prices)
    )
    if is_binary_settled:
        settlement = 1.0 if prices[idx] >= 0.999 else 0.0
        return True, settlement, f"resolved_binary ({'WIN' if settlement == 1.0 else 'LOSS'})"

    uma_status = str(market.get("umaResolutionStatus") or "").lower()
    if (
        uma_status == "resolved"
        and abs(sum(prices) - 1.0) < 0.01
        and all(abs(p - 0.5) < 0.01 for p in prices)
    ):
        return True, 0.5, "resolved_50_50_void"

    return False, None, f"closed_pending_settlement (prices={prices})"


def parse_temperature_events(
    raw_events: Sequence[dict[str, Any]],
    station_registry: StationRegistry,
    horizons_days: Sequence[int] = (0, 1, 2),
    now_utc: datetime | None = None,
) -> tuple[list[TemperatureEvent], list[str]]:
    """Filter and parse raw Gamma events into validated Highest Temperature events.

    Returns:
      (valid_events, skipped_station_reasons)
    """
    now = now_utc or datetime.now(timezone.utc)
    allowed_horizons = set(horizons_days)
    parsed_events: list[TemperatureEvent] = []
    skipped_stations: list[str] = []
    seen_slugs: set[str] = set()

    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        slug = str(ev.get("slug") or "").strip()
        if not slug or slug in seen_slugs:
            continue
        title = str(ev.get("title") or "").strip()

        parsed_cd = parse_event_city_and_date(title, slug, ev.get("endDate"))
        if parsed_cd is None:
            continue
        city_raw, target_date = parsed_cd

        raw_markets = ev.get("markets")
        if not isinstance(raw_markets, list) or len(raw_markets) < 2:
            continue

        # Resolution source may be on the event or on nested markets
        res_src = ev.get("resolutionSource") or raw_markets[0].get("resolutionSource")
        desc = ev.get("description") or raw_markets[0].get("description")

        station, match_reason = station_registry.match_event(city_raw, res_src, desc)
        if station is None:
            skipped_stations.append(f"{city_raw} ({slug}): {match_reason}")
            continue

        now_local = now.astimezone(station.tz)
        horizon_days = (target_date - now_local.date()).days
        if horizon_days not in allowed_horizons:
            continue

        end_of_target_day = datetime.combine(
            target_date + timedelta(days=1),
            time(0, 0),
            tzinfo=station.tz,
        )
        hours_to_day_end = (end_of_target_day - now_local).total_seconds() / 3600.0

        bucket_markets: list[BucketMarket] = []
        valid_event = True
        for m in raw_markets:
            if not isinstance(m, dict):
                valid_event = False
                break
            if m.get("closed") or m.get("acceptingOrders") is False:
                valid_event = False
                break

            label = str(m.get("groupItemTitle") or "").strip()
            bucket = parse_bucket_label(label)
            if bucket is None:
                logger.warning("Не удалось распарсить бакет %r в событии %s", label, slug)
                valid_event = False
                break

            outcomes = [str(o).strip().lower() for o in parse_json_list(m.get("outcomes"))]
            token_ids = [str(t).strip() for t in parse_json_list(m.get("clobTokenIds"))]
            raw_prices = parse_json_list(m.get("outcomePrices"))
            condition_id = str(m.get("conditionId") or "").strip()

            if len(outcomes) < 2 or len(token_ids) < 2 or not condition_id:
                valid_event = False
                break
            if "yes" not in outcomes or "no" not in outcomes:
                valid_event = False
                break

            yes_idx = outcomes.index("yes")
            no_idx = outcomes.index("no")
            if yes_idx >= len(token_ids) or no_idx >= len(token_ids):
                valid_event = False
                break

            yes_price: float | None = None
            no_price: float | None = None
            if len(raw_prices) > max(yes_idx, no_idx):
                try:
                    yes_price = float(raw_prices[yes_idx])
                    no_price = float(raw_prices[no_idx])
                except (TypeError, ValueError):
                    pass

            try:
                order_min_size = float(m.get("orderMinSize") or 5.0)
            except (TypeError, ValueError):
                order_min_size = 5.0

            bucket_markets.append(
                BucketMarket(
                    condition_id=condition_id,
                    bucket=bucket,
                    question=str(m.get("question") or label),
                    yes_token_id=token_ids[yes_idx],
                    no_token_id=token_ids[no_idx],
                    gamma_yes_price=yes_price,
                    gamma_no_price=no_price,
                    order_min_size=order_min_size,
                )
            )

        if not valid_event or len(bucket_markets) < 2:
            continue

        # Sort buckets from lowest temperature to highest and validate contiguous partition
        bucket_markets.sort(key=lambda bm: (bm.bucket.low, bm.bucket.high))
        part_ok, part_reason = validate_bucket_partition(
            [bm.bucket for bm in bucket_markets],
            expected_unit=station.unit,
        )
        if not part_ok:
            logger.warning("Пропуск события %s (%s): некорректные бакеты (%s)", slug, station.city, part_reason)
            continue

        seen_slugs.add(slug)
        parsed_events.append(
            TemperatureEvent(
                event_slug=slug,
                title=title,
                city=station.city,
                station=station,
                target_date=target_date,
                horizon_days=horizon_days,
                hours_to_day_end=hours_to_day_end,
                markets=bucket_markets,
            )
        )

    parsed_events.sort(key=lambda e: (e.horizon_days, e.city, e.target_date))
    return parsed_events, skipped_stations


class PolymarketWeatherClient:
    """Async read-only client for Polymarket Gamma, CLOB, and Geoblock endpoints."""

    def __init__(
        self,
        timeout: float = 25.0,
        max_retries: int = 2,
        clob_concurrency: int = 8,
        proxy_url: str | None = None,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._clob_sem = asyncio.Semaphore(max(1, clob_concurrency))
        self._proxy_url = (proxy_url or "").strip() or None
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> PolymarketWeatherClient:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is None:
            client_kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(self._timeout, connect=10.0),
                "headers": {
                    "User-Agent": "Mozilla/5.0 (compatible; PolyWeatherSim/1.0)",
                    "Accept": "application/json",
                },
                "limits": httpx.Limits(max_connections=30, max_keepalive_connections=15),
                "follow_redirects": True,
            }
            if self._proxy_url:
                client_kwargs["proxy"] = self._proxy_url
            self._client = httpx.AsyncClient(**client_kwargs)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("PolymarketWeatherClient is not started. Call start() first.")
        return self._client

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        last_err: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self.client.get(url, params=params)
                if resp.status_code == 404 and allow_404:
                    return None
                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("Retry-After", 1.5 * (attempt + 1)))
                    if attempt < self._max_retries:
                        await asyncio.sleep(min(retry_after, 8.0))
                        continue
                    raise PolymarketAPIError(f"HTTP 429 rate-limited on {url}")
                if resp.status_code >= 500:
                    if attempt < self._max_retries:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue
                    raise PolymarketAPIError(f"HTTP {resp.status_code} on {url}: {resp.text[:200]}")
                if resp.status_code >= 400:
                    raise PolymarketAPIError(f"HTTP {resp.status_code} on {url}: {resp.text[:300]}")
                return resp.json()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue
                err_txt = str(exc)
                if self._proxy_url:
                    err_txt = err_txt.replace(self._proxy_url, "***")
                raise PolymarketAPIError(f"Network error calling {url}: {err_txt}") from exc
            except ValueError as exc:
                raise PolymarketAPIError(f"Invalid JSON from {url}: {exc}") from exc
        raise PolymarketAPIError(f"Failed calling {url}: {last_err}")

    async def check_geoblock(self) -> dict[str, Any]:
        data = await self._get_json(GEOBLOCK_URL)
        if not isinstance(data, dict):
            raise PolymarketAPIError(f"Unexpected geoblock payload: {type(data)}")
        return {
            "blocked": bool(data.get("blocked", False)),
            "ip": str(data.get("ip", "unknown")),
            "country": str(data.get("country", "unknown")),
            "region": str(data.get("region", "")),
        }

    async def fetch_active_highest_temp_events(self) -> list[dict[str, Any]]:
        """Fetch all active, non-closed highest-temperature events via Gamma API."""
        events: list[dict[str, Any]] = []
        offset = 0
        limit = 100
        while True:
            batch = await self._get_json(
                f"{GAMMA_API_BASE}/events",
                params={
                    "tag_slug": "highest-temperature",
                    "active": "true",
                    "closed": "false",
                    "limit": limit,
                    "offset": offset,
                },
            )
            if not isinstance(batch, list):
                raise PolymarketAPIError(f"Unexpected Gamma /events response: {type(batch)}")
            if not batch:
                break
            events.extend(e for e in batch if isinstance(e, dict))
            if len(batch) < limit:
                break
            offset += limit
        return events

    async def get_orderbook(self, token_id: str) -> dict[str, Any] | None:
        """Fetch live CLOB orderbook; returns None on 404 (market closed / no book)."""
        async with self._clob_sem:
            payload = await self._get_json(
                f"{CLOB_API_BASE}/book",
                params={"token_id": str(token_id)},
                allow_404=True,
            )
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise PolymarketAPIError(f"Unexpected CLOB /book payload: {type(payload)}")
        return payload

    async def get_market_for_resolution(self, condition_id: str) -> dict[str, Any] | None:
        """Query Gamma API for market resolution state.

        IMPORTANT (verified live): Gamma `/markets?condition_ids=<cid>` defaults to open markets
        only and returns [] once a market closes. Querying with `closed=true` first reliably
        returns freshly closed and settled temperature markets without CDN lag.
        """
        cid_low = condition_id.lower()
        for extra_params in ({"closed": "true"}, {}):
            params = {"condition_ids": condition_id, **extra_params}
            payload = await self._get_json(f"{GAMMA_API_BASE}/markets", params=params)
            if not isinstance(payload, list):
                raise PolymarketAPIError(f"Unexpected Gamma /markets payload: {type(payload)}")
            for m in payload:
                if isinstance(m, dict) and str(m.get("conditionId", "")).lower() == cid_low:
                    return m
            if payload and isinstance(payload[0], dict):
                return payload[0]
        return None
