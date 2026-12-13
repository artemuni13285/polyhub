from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Sequence

import httpx

logger = logging.getLogger(__name__)

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"

CRYPTO_EVENT_TAGS: tuple[str, ...] = (
    "crypto-prices",
    "bitcoin",
    "ethereum",
    "solana",
    "hit-price",
)


class PolymarketAPIError(RuntimeError):
    """Raised on critical network / 5xx / malformed response errors from Polymarket APIs."""


@dataclass(slots=True)
class RawCryptoMarket:
    event_slug: str
    event_title: str
    condition_id: str
    question: str
    group_item_title: str
    end_date_raw: str | None
    yes_token_id: str
    no_token_id: str
    gamma_yes_price: float | None
    gamma_no_price: float | None
    liquidity_num: float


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


def parse_market_resolution(
    market: dict[str, Any],
    token_id: str,
    outcome: str = "",
) -> tuple[bool, float | None, str]:
    """Evaluate official resolution across either CLOB `/markets/{cid}` or Gamma `/markets` schema."""
    if not market.get("closed"):
        return False, None, "market_open"

    target_tid = str(token_id or "").strip()
    outcome_low = str(outcome or "").strip().lower()

    # Schema 1: CLOB /markets/{condition_id} with authoritative tokens[].winner
    clob_tokens = market.get("tokens")
    if isinstance(clob_tokens, list) and len(clob_tokens) >= 2:
        matched: dict[str, Any] | None = None
        if target_tid:
            for tok in clob_tokens:
                if isinstance(tok, dict) and str(tok.get("token_id") or "").strip() == target_tid:
                    matched = tok
                    break
        if matched is None and outcome_low:
            for tok in clob_tokens:
                if isinstance(tok, dict) and str(tok.get("outcome") or "").strip().lower() == outcome_low:
                    matched = tok
                    break
        if matched is None:
            return False, None, "token_not_found_in_clob_market"

        if any(isinstance(tok, dict) and tok.get("winner") is True for tok in clob_tokens):
            is_win = matched.get("winner") is True
            final_price = 1.0 if is_win else 0.0
            return (
                True,
                final_price,
                f"resolved_binary ({'WIN' if is_win else 'LOSS'}; source=clob_winner)",
            )

        try:
            tok_prices = [float(tok.get("price")) for tok in clob_tokens if isinstance(tok, dict)]
            matched_px = float(matched.get("price"))
        except (TypeError, ValueError):
            tok_prices = []
            matched_px = -1.0

        if (
            len(tok_prices) >= 2
            and all((p >= 0.99 or p <= 0.01) for p in tok_prices)
            and any(p >= 0.99 for p in tok_prices)
        ):
            is_win = matched_px >= 0.99
            final_price = 1.0 if is_win else 0.0
            return (
                True,
                final_price,
                f"resolved_binary ({'WIN' if is_win else 'LOSS'}; source=clob_price)",
            )
        return False, None, "closed_pending_resolution (clob_no_winner_yet)"

    # Schema 2: Gamma /markets?condition_ids=...&closed=true
    raw_prices = parse_json_list(market.get("outcomePrices"))
    token_ids = [str(t).strip() for t in parse_json_list(market.get("clobTokenIds"))]
    outcomes = [str(o) for o in parse_json_list(market.get("outcomes"))]

    if len(raw_prices) < 2:
        return False, None, "missing_outcome_prices"

    try:
        prices = [float(p) for p in raw_prices]
    except (TypeError, ValueError):
        return False, None, "invalid_outcome_prices"

    idx: int | None = None
    if target_tid and target_tid in token_ids:
        idx = token_ids.index(target_tid)
    elif outcome_low:
        for i, name in enumerate(outcomes):
            if name.strip().lower() == outcome_low:
                idx = i
                break

    if idx is None or idx >= len(prices):
        return False, None, "token_not_found_in_market"

    is_binary_settled = (
        all((p >= 0.99 or p <= 0.01) for p in prices)
        and any(p >= 0.99 for p in prices)
    )
    if is_binary_settled:
        settlement = 1.0 if prices[idx] >= 0.99 else 0.0
        return True, settlement, f"resolved_binary ({'WIN' if settlement == 1.0 else 'LOSS'}; source=gamma)"

    uma_status = str(market.get("umaResolutionStatus") or "").lower()
    if (
        uma_status == "resolved"
        and abs(sum(prices) - 1.0) < 0.01
        and all(abs(p - 0.5) < 0.01 for p in prices)
    ):
        return True, 0.5, "resolved_50_50_void"

    return False, None, f"closed_pending_resolution (prices={prices})"


def resolve_position_from_sources(
    clob_market: dict[str, Any] | None,
    gamma_market: dict[str, Any] | None,
    token_id: str,
    outcome: str = "",
) -> tuple[bool, float | None, str]:
    """Two-circuit official resolver: prefers CLOB /markets/{cid} winner flag, falls back to Gamma closed=true."""
    clob_note = ""
    if isinstance(clob_market, dict):
        ok, px, note = parse_market_resolution(clob_market, token_id, outcome)
        if ok and px is not None:
            return True, px, note
        clob_note = note

    gamma_note = ""
    if isinstance(gamma_market, dict):
        ok, px, note = parse_market_resolution(gamma_market, token_id, outcome)
        if ok and px is not None:
            return True, px, note
        gamma_note = note

    if clob_market is None and gamma_market is None:
        return False, None, "market_not_found_in_clob_or_gamma"
    return False, None, clob_note or gamma_note or "market_open"


def extract_candidate_markets_from_events(raw_events: Sequence[dict[str, Any]]) -> list[RawCryptoMarket]:
    """Flatten active Gamma events into deduplicated open binary Yes/No markets."""
    seen_cids: set[str] = set()
    result: list[RawCryptoMarket] = []

    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        ev_slug = str(ev.get("slug") or "").strip()
        ev_title = str(ev.get("title") or "").strip()
        ev_end = ev.get("endDate") or ev.get("endDateIso")
        markets = ev.get("markets")
        if not isinstance(markets, list):
            continue

        for m in markets:
            if not isinstance(m, dict):
                continue
            if m.get("closed") or m.get("acceptingOrders") is False:
                continue
            cid = str(m.get("conditionId") or "").strip()
            if not cid or cid.lower() in seen_cids:
                continue

            outcomes = [str(o).strip().lower() for o in parse_json_list(m.get("outcomes"))]
            token_ids = [str(t).strip() for t in parse_json_list(m.get("clobTokenIds"))]
            raw_prices = parse_json_list(m.get("outcomePrices"))

            if len(outcomes) != 2 or len(token_ids) < 2:
                continue
            if "yes" not in outcomes or "no" not in outcomes:
                continue

            yes_idx = outcomes.index("yes")
            no_idx = outcomes.index("no")
            if yes_idx >= len(token_ids) or no_idx >= len(token_ids):
                continue

            yes_px: float | None = None
            no_px: float | None = None
            if len(raw_prices) > max(yes_idx, no_idx):
                try:
                    yes_px = float(raw_prices[yes_idx])
                    no_px = float(raw_prices[no_idx])
                except (TypeError, ValueError):
                    pass

            try:
                liq = float(m.get("liquidityNum") or m.get("liquidityClob") or m.get("liquidity") or 0.0)
            except (TypeError, ValueError):
                liq = 0.0

            m_end = m.get("endDate") or m.get("endDateIso") or ev_end
            seen_cids.add(cid.lower())
            result.append(
                RawCryptoMarket(
                    event_slug=ev_slug,
                    event_title=ev_title,
                    condition_id=cid,
                    question=str(m.get("question") or ev_title).strip(),
                    group_item_title=str(m.get("groupItemTitle") or "").strip(),
                    end_date_raw=str(m_end).strip() if m_end else None,
                    yes_token_id=token_ids[yes_idx],
                    no_token_id=token_ids[no_idx],
                    gamma_yes_price=yes_px,
                    gamma_no_price=no_px,
                    liquidity_num=liq,
                )
            )
    return result


class PolymarketCryptoClient:
    """Async read-only client for Polymarket Gamma /events/keyset, CLOB orderbooks, and two-circuit resolution."""

    def __init__(
        self,
        timeout: float = 25.0,
        max_retries: int = 2,
        clob_concurrency: int = 8,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._clob_sem = asyncio.Semaphore(max(1, clob_concurrency))
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> PolymarketCryptoClient:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; PolyCryptoSim/1.0)",
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                },
                limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("PolymarketCryptoClient is not started. Call start() first.")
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
                raise PolymarketAPIError(f"Network error calling {url}: {exc}") from exc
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

    async def fetch_active_crypto_events(
        self,
        tags: Sequence[str] = CRYPTO_EVENT_TAGS,
        max_pages_per_tag: int = 12,
    ) -> list[dict[str, Any]]:
        """Fetch active non-closed crypto events via Gamma /events/keyset with deduplication."""
        seen_slugs: set[str] = set()
        events: list[dict[str, Any]] = []

        for tag in tags:
            cursor: str | None = None
            for _page in range(max_pages_per_tag):
                params: dict[str, Any] = {
                    "tag_slug": tag,
                    "active": "true",
                    "closed": "false",
                    "limit": 100,
                }
                if cursor:
                    params["after_cursor"] = cursor
                try:
                    data = await self._get_json(f"{GAMMA_API_BASE}/events/keyset", params=params)
                except PolymarketAPIError as exc:
                    logger.warning("Gamma /events/keyset failed for tag=%s: %s", tag, exc)
                    break

                if isinstance(data, dict):
                    batch = data.get("events") or []
                    cursor = data.get("next_cursor")
                elif isinstance(data, list):
                    batch = data
                    cursor = None
                else:
                    break

                if not batch:
                    break
                for ev in batch:
                    if not isinstance(ev, dict):
                        continue
                    slug = str(ev.get("slug") or "").strip()
                    if slug and slug not in seen_slugs:
                        seen_slugs.add(slug)
                        events.append(ev)

                if not cursor or len(batch) < 100:
                    break

        return events

    async def get_orderbook(self, token_id: str) -> dict[str, Any] | None:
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

    async def get_clob_market(self, condition_id: str) -> dict[str, Any] | None:
        cid = (condition_id or "").strip()
        if not cid:
            return None
        payload = await self._get_json(f"{CLOB_API_BASE}/markets/{cid}", allow_404=True)
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise PolymarketAPIError(f"Unexpected CLOB /markets payload: {type(payload)}")
        return payload

    async def get_gamma_market_for_resolution(self, condition_id: str) -> dict[str, Any] | None:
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
