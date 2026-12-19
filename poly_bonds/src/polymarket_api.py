"""Async Polymarket Gamma + CLOB HTTP client for sim_poly_bonds (batch /books, 429 backoff, resolution)."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

import httpx

logger = logging.getLogger("poly_bonds.api")

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CLOB_API_BASE = "https://clob.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
USER_AGENT = "PolyHub-SimPolyBonds/1.0"


class PolymarketAPIError(RuntimeError):
    """Raised when Gamma/CLOB endpoints fail across retries."""


def parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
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
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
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


def resolve_position_from_sources(
    clob_market: Mapping[str, Any] | None,
    gamma_market: Mapping[str, Any] | None,
    token_id: str,
    side: str,
) -> tuple[bool, float | None, str]:
    """Two-circuit binary resolution checker (CLOB primary, Gamma fallback)."""
    tok = str(token_id or "").strip()
    side_up = str(side or "YES").strip().upper()

    if isinstance(clob_market, Mapping):
        tokens = clob_market.get("tokens")
        if isinstance(tokens, list) and tokens:
            has_winner = any(isinstance(t, Mapping) and t.get("winner") is True for t in tokens)
            if has_winner:
                for t in tokens:
                    if not isinstance(t, Mapping):
                        continue
                    t_id = str(t.get("token_id") or "").strip()
                    t_out = str(t.get("outcome") or "").strip().upper()
                    if (tok and t_id == tok) or (not tok and t_out == side_up):
                        won = t.get("winner") is True
                        return True, (1.0 if won else 0.0), f"clob_winner ({'WIN' if won else 'LOSS'})"

    if isinstance(gamma_market, Mapping):
        is_closed = gamma_market.get("closed") is True
        uma_status = str(gamma_market.get("umaResolutionStatus") or "").strip().lower()
        outcomes = [str(o).strip().upper() for o in parse_json_list(gamma_market.get("outcomes"))]
        token_ids = [str(t).strip() for t in parse_json_list(gamma_market.get("clobTokenIds"))]
        raw_prices = parse_json_list(gamma_market.get("outcomePrices"))
        if (is_closed or uma_status == "resolved") and len(outcomes) == len(raw_prices) and outcomes:
            try:
                prices = [float(p) for p in raw_prices]
            except (TypeError, ValueError):
                prices = []
            if prices and max(prices) >= 0.99 and min(prices) <= 0.01:
                idx = -1
                if tok and tok in token_ids:
                    idx = token_ids.index(tok)
                elif side_up in outcomes:
                    idx = outcomes.index(side_up)
                if 0 <= idx < len(prices):
                    px = 1.0 if prices[idx] >= 0.99 else 0.0
                    return True, px, f"gamma_resolved ({'WIN' if px >= 0.5 else 'LOSS'})"

    return False, None, "open"


class PolymarketBondsClient:
    """Async read-only Polymarket Gamma + CLOB client with batch `/books` and 429 retry."""

    def __init__(self, *, timeout_seconds: float = 18.0, max_retries: int = 3) -> None:
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._client: httpx.AsyncClient | None = None
        self.http_429_count: int = 0

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=8.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("PolymarketBondsClient is not started. Call start() first.")
        return self._client

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                resp = await self.client.request(method, url, params=params, json=json_body)
                if resp.status_code == 429:
                    self.http_429_count += 1
                    retry_after = float(resp.headers.get("Retry-After", "0") or 0)
                    delay = max(retry_after, (1.5 * (2**attempt)) + random.uniform(0.1, 0.5))
                    logger.warning("HTTP 429 from %s; backing off %.2fs", url, delay)
                    await asyncio.sleep(delay)
                    continue
                if resp.status_code >= 500:
                    delay = (0.8 * (2**attempt)) + random.uniform(0.05, 0.3)
                    await asyncio.sleep(delay)
                    continue
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                return resp.json()
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if attempt + 1 < self._max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
        raise PolymarketAPIError(f"Request failed {method} {url}: {last_exc}")

    async def check_geoblock(self) -> dict[str, Any]:
        try:
            data = await self._request_json("GET", GEOBLOCK_URL)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.debug("Geoblock preflight skipped: %s", exc)
        return {"blocked": None, "country": "unknown"}

    async def fetch_candidate_markets(
        self,
        *,
        max_hours_to_end: float = 72.0,
        max_pages_soon: int = 3,
        max_pages_top: int = 3,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch active non-closed Gamma markets from two slices:
        1. Markets with `end_date_max = now + 72h` (includes past-endDate markets awaiting UMA settlement).
        2. Top-volume active markets (captures early `umaResolutionStatus == 'proposed'` markets).
        """
        now = datetime.now(timezone.utc)
        end_max = (now + timedelta(hours=max_hours_to_end)).strftime("%Y-%m-%dT%H:%M:%SZ")
        dedup: dict[str, dict[str, Any]] = {}

        # Slice 1: past-endDate + ending within 72h
        for page in range(max_pages_soon):
            params = {
                "active": "true",
                "closed": "false",
                "limit": per_page,
                "offset": page * per_page,
                "order": "volumeNum",
                "ascending": "false",
                "end_date_max": end_max,
            }
            batch = await self._request_json("GET", f"{GAMMA_API_BASE}/markets", params=params)
            if not isinstance(batch, list) or not batch:
                break
            for m in batch:
                if isinstance(m, dict):
                    cid = str(m.get("conditionId") or "").strip().lower()
                    if cid and cid not in dedup:
                        dedup[cid] = m
            if len(batch) < per_page:
                break

        # Slice 2: top-volume active markets (catches early proposed/disputed outcomes)
        for page in range(max_pages_top):
            params = {
                "active": "true",
                "closed": "false",
                "limit": per_page,
                "offset": page * per_page,
                "order": "volumeNum",
                "ascending": "false",
            }
            batch = await self._request_json("GET", f"{GAMMA_API_BASE}/markets", params=params)
            if not isinstance(batch, list) or not batch:
                break
            for m in batch:
                if isinstance(m, dict):
                    cid = str(m.get("conditionId") or "").strip().lower()
                    if cid and cid not in dedup:
                        dedup[cid] = m
            if len(batch) < per_page:
                break

        return list(dedup.values())

    async def get_orderbooks_batch(
        self,
        token_ids: Sequence[str],
        *,
        chunk_size: int = 30,
    ) -> dict[str, dict[str, Any]]:
        """Batch fetch live CLOB orderbooks via `POST /books` with single `/book` fallback."""
        unique_ids = list(dict.fromkeys(str(t).strip() for t in token_ids if str(t).strip()))
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[i : i + chunk_size]
            payload = [{"token_id": tid} for tid in chunk]
            try:
                data = await self._request_json("POST", f"{CLOB_API_BASE}/books", json_body=payload)
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            aid = str(item.get("asset_id") or item.get("token_id") or "").strip()
                            if aid:
                                out[aid] = item
                    continue
            except PolymarketAPIError as exc:
                logger.warning("Batch /books failed (%s); falling back to single /book", exc)

            for tid in chunk:
                if tid in out:
                    continue
                try:
                    single = await self._request_json("GET", f"{CLOB_API_BASE}/book", params={"token_id": tid})
                    if isinstance(single, dict):
                        out[tid] = single
                except PolymarketAPIError:
                    continue
        return out

    async def get_clob_market(self, condition_id: str) -> dict[str, Any] | None:
        data = await self._request_json("GET", f"{CLOB_API_BASE}/markets/{condition_id}")
        return data if isinstance(data, dict) else None

    async def get_gamma_market_by_condition(self, condition_id: str) -> dict[str, Any] | None:
        data = await self._request_json(
            "GET",
            f"{GAMMA_API_BASE}/markets",
            params={"condition_ids": condition_id},
        )
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        return None
