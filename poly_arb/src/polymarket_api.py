"""Async Polymarket Gamma + CLOB read-only client with batch /books fetching and rate-limit safety."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

import httpx

logger = logging.getLogger("poly_arb.api")

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"


class PolymarketAPIError(RuntimeError):
    """Raised on network / 5xx / 429 exhaustion errors from Polymarket APIs."""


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


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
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
            return True, final_price, f"resolved_binary ({'WIN' if is_win else 'LOSS'}; source=clob_winner)"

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
            return True, final_price, f"resolved_binary ({'WIN' if is_win else 'LOSS'}; source=clob_price)"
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
    """Two-circuit official resolver: prefers CLOB /markets/{cid} winner flag, falls back to Gamma."""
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


class PolymarketArbClient:
    """Async read-only Polymarket Gamma & CLOB client with batch `/books` and 429 protection."""

    def __init__(
        self,
        timeout: float = 25.0,
        max_retries: int = 2,
        clob_concurrency: int = 5,
        batch_size: int = 30,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._clob_sem = asyncio.Semaphore(max(1, clob_concurrency))
        self._batch_size = max(1, min(50, batch_size))
        self._client: httpx.AsyncClient | None = None
        self.http_429_count: int = 0

    async def __aenter__(self) -> "PolymarketArbClient":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; PolyArbSim/1.0)",
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                },
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("PolymarketArbClient is not started. Call start() first.")
        return self._client

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        allow_404: bool = False,
    ) -> Any:
        last_err: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self.client.request(method, url, params=params, json=json_body)
                if resp.status_code == 404 and allow_404:
                    return None
                if resp.status_code == 429:
                    self.http_429_count += 1
                    retry_after = float(resp.headers.get("Retry-After", 2.0 * (attempt + 1)))
                    if attempt < self._max_retries:
                        await asyncio.sleep(min(retry_after, 10.0))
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
        data = await self._request_json("GET", GEOBLOCK_URL)
        if not isinstance(data, dict):
            raise PolymarketAPIError(f"Unexpected geoblock payload: {type(data)}")
        return {
            "blocked": bool(data.get("blocked", False)),
            "ip": str(data.get("ip", "unknown")),
            "country": str(data.get("country", "unknown")),
            "region": str(data.get("region", "")),
        }

    async def fetch_active_events(
        self,
        *,
        max_days_to_expiry: float = 30.0,
        max_pages: int = 6,
        limit: int = 100,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch highest-liquidity active non-closed Gamma events settling within `max_days_to_expiry`."""
        now = now_utc or datetime.now(timezone.utc)
        end_min = (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_max = (now + timedelta(days=max_days_to_expiry)).strftime("%Y-%m-%dT%H:%M:%SZ")

        seen_slugs: set[str] = set()
        events: list[dict[str, Any]] = []

        for page in range(max_pages):
            params: dict[str, Any] = {
                "active": "true",
                "closed": "false",
                "limit": limit,
                "offset": page * limit,
                "order": "liquidity",
                "ascending": "false",
                "end_date_min": end_min,
                "end_date_max": end_max,
            }
            batch = await self._request_json("GET", f"{GAMMA_API_BASE}/events", params=params)
            if not isinstance(batch, list) or not batch:
                break
            for ev in batch:
                if not isinstance(ev, dict):
                    continue
                slug = str(ev.get("slug") or ev.get("id") or "").strip()
                if slug and slug not in seen_slugs:
                    seen_slugs.add(slug)
                    events.append(ev)
            if len(batch) < limit:
                break
            await asyncio.sleep(0.15)
        return events

    async def get_orderbook(self, token_id: str) -> dict[str, Any] | None:
        async with self._clob_sem:
            payload = await self._request_json(
                "GET",
                f"{CLOB_API_BASE}/book",
                params={"token_id": str(token_id)},
                allow_404=True,
            )
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise PolymarketAPIError(f"Unexpected CLOB /book payload: {type(payload)}")
        return payload

    async def get_orderbooks_batch(self, token_ids: Sequence[str]) -> dict[str, dict[str, Any] | None]:
        """Fetch multiple CLOB orderbooks efficiently via `POST /books` with per-token fallback."""
        unique_ids = list(dict.fromkeys(str(t).strip() for t in token_ids if str(t).strip()))
        result: dict[str, dict[str, Any] | None] = {tid: None for tid in unique_ids}
        if not unique_ids:
            return result

        for i in range(0, len(unique_ids), self._batch_size):
            chunk = unique_ids[i : i + self._batch_size]
            body = [{"token_id": tid} for tid in chunk]
            try:
                async with self._clob_sem:
                    payload = await self._request_json(
                        "POST",
                        f"{CLOB_API_BASE}/books",
                        json_body=body,
                    )
                if isinstance(payload, list):
                    for item in payload:
                        if not isinstance(item, dict):
                            continue
                        aid = str(item.get("asset_id") or item.get("token_id") or "").strip()
                        if aid in result:
                            result[aid] = item
                    continue
            except PolymarketAPIError as exc:
                logger.warning("CLOB batch /books failed (%s); falling back to single /book calls", exc)

            # Fallback for this chunk
            for tid in chunk:
                try:
                    result[tid] = await self.get_orderbook(tid)
                except PolymarketAPIError:
                    result[tid] = None

            if i + self._batch_size < len(unique_ids):
                await asyncio.sleep(0.1)

        return result

    async def get_clob_market(self, condition_id: str) -> dict[str, Any] | None:
        cid = (condition_id or "").strip()
        if not cid:
            return None
        async with self._clob_sem:
            payload = await self._request_json("GET", f"{CLOB_API_BASE}/markets/{cid}", allow_404=True)
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise PolymarketAPIError(f"Unexpected CLOB /markets payload: {type(payload)}")
        return payload

    async def get_gamma_market_for_resolution(self, condition_id: str) -> dict[str, Any] | None:
        cid_low = condition_id.lower()
        for extra_params in ({"closed": "true"}, {}):
            params = {"condition_ids": condition_id, **extra_params}
            payload = await self._request_json("GET", f"{GAMMA_API_BASE}/markets", params=params)
            if not isinstance(payload, list):
                raise PolymarketAPIError(f"Unexpected Gamma /markets payload: {type(payload)}")
            for m in payload:
                if isinstance(m, dict) and str(m.get("conditionId", "")).lower() == cid_low:
                    return m
            if payload and isinstance(payload[0], dict):
                return payload[0]
        return None
