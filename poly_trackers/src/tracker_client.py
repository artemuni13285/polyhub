"""Async client for Polymarket official XTracker API, Gamma API, and CLOB orderbooks."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Sequence

import httpx

from .buckets import parse_iso_utc

logger = logging.getLogger("poly_trackers.client")


class TrackersAPIClient:
    """Polite async HTTP client for XTracker (`xtracker.polymarket.com`), Gamma, and CLOB."""

    GAMMA_BASE = "https://gamma-api.polymarket.com"
    CLOB_BASE = "https://clob.polymarket.com"

    def __init__(
        self,
        *,
        xtracker_base_url: str = "https://xtracker.polymarket.com",
        timeout_seconds: float = 15.0,
    ) -> None:
        self.xtracker_base = xtracker_base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._client: httpx.AsyncClient | None = None
        self.http_429_count: int = 0

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                headers={"User-Agent": "polyhub-sim-trackers/1.0", "Accept": "application/json"},
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("TrackersAPIClient not started. Call start() first.")
        return self._client

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        retries: int = 2,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                resp = await self.client.request(method, url, params=params, json=json_body)
                if resp.status_code == 429:
                    self.http_429_count += 1
                    delay = min(10.0, 2.0 * (attempt + 1))
                    logger.warning("HTTP 429 on %s — backing off %.1fs", url, delay)
                    await asyncio.sleep(delay)
                    continue
                if resp.status_code in (500, 502, 503, 504) and attempt < retries:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Request failed without exception: {url}")

    # ------------------------------------------------------------------
    # Official Polymarket XTracker API (`https://xtracker.polymarket.com`)
    # ------------------------------------------------------------------

    async def fetch_active_trackings(self) -> list[dict[str, Any]]:
        """GET `/api/trackings?active=true` -> active count-market trackings with `marketLink` & `user.lastSync`."""
        payload = await self._request_json(
            "GET",
            f"{self.xtracker_base}/api/trackings",
            params={"active": "true"},
        )
        data = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    async def fetch_tracking_detail(self, tracking_id: str) -> dict[str, Any] | None:
        """GET `/api/trackings/{id}?includeStats=true` -> live `stats.total` (`N_now`) & freshness info."""
        payload = await self._request_json(
            "GET",
            f"{self.xtracker_base}/api/trackings/{tracking_id}",
            params={"includeStats": "true"},
        )
        data = payload.get("data") if isinstance(payload, dict) else payload
        return data if isinstance(data, dict) else None

    async def fetch_user_posts(
        self,
        handle: str,
        *,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[datetime]:
        """GET `/api/users/{handle}/posts?startDate=...&endDate=...` -> UTC timestamps of historical posts.

        Always passes explicit `startDate` & `endDate` to avoid downloading multi-megabyte full history.
        """
        start_iso = start_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = end_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = await self._request_json(
            "GET",
            f"{self.xtracker_base}/api/users/{handle}/posts",
            params={"startDate": start_iso, "endDate": end_iso},
        )
        data = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(data, list):
            return []
        out: list[datetime] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            dt = parse_iso_utc(str(row.get("createdAt") or row.get("created_at") or ""))
            if dt is not None:
                out.append(dt)
        return out

    # ------------------------------------------------------------------
    # Polymarket Gamma & CLOB APIs
    # ------------------------------------------------------------------

    async def fetch_gamma_event_by_slug(self, slug: str) -> dict[str, Any] | None:
        payload = await self._request_json(
            "GET",
            f"{self.GAMMA_BASE}/events",
            params={"slug": slug},
        )
        if isinstance(payload, list) and payload:
            first = payload[0]
            return first if isinstance(first, dict) else None
        if isinstance(payload, dict) and payload.get("slug"):
            return payload
        return None

    async def fetch_clob_books_batch(self, token_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Batch-fetch CLOB orderbooks via `POST /books` (chunked at 40 tokens to stay polite)."""
        unique = list(dict.fromkeys(t.strip() for t in token_ids if t and t.strip()))
        result: dict[str, dict[str, Any]] = {}
        chunk_size = 40
        for i in range(0, len(unique), chunk_size):
            chunk = unique[i : i + chunk_size]
            body = [{"token_id": tid} for tid in chunk]
            try:
                payload = await self._request_json("POST", f"{self.CLOB_BASE}/books", json_body=body)
                if isinstance(payload, list):
                    for item in payload:
                        if isinstance(item, dict):
                            aid = str(item.get("asset_id") or item.get("token_id") or "").strip()
                            if aid:
                                result[aid] = item
            except Exception as exc:  # noqa: BLE001
                logger.warning("CLOB batch /books failed (%s), falling back to per-token /book", exc)
                for tid in chunk:
                    b = await self.fetch_clob_book(tid)
                    if b is not None:
                        result[tid] = b
            if i + chunk_size < len(unique):
                await asyncio.sleep(0.15)
        return result

    async def fetch_clob_book(self, token_id: str) -> dict[str, Any] | None:
        try:
            payload = await self._request_json(
                "GET",
                f"{self.CLOB_BASE}/book",
                params={"token_id": token_id},
            )
            return payload if isinstance(payload, dict) else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("CLOB /book error for %s: %s", token_id[:16], exc)
            return None

    async def fetch_market_resolution(self, condition_id: str, token_id: str) -> float | None:
        """Two-circuit resolution lookup: CLOB `/markets/{cid}` first, then Gamma `/markets?condition_ids={cid}`."""
        cid = condition_id.strip()
        tid = token_id.strip()
        # 1. CLOB authoritative `tokens[].winner`
        try:
            clob_m = await self._request_json("GET", f"{self.CLOB_BASE}/markets/{cid}")
            if isinstance(clob_m, dict) and bool(clob_m.get("closed")):
                tokens = clob_m.get("tokens")
                if isinstance(tokens, list):
                    for t in tokens:
                        if isinstance(t, dict) and str(t.get("token_id") or "").strip() == tid:
                            if t.get("winner") is True:
                                return 1.0
                            if t.get("winner") is False:
                                # Ensure another token actually won before declaring 0.0
                                if any(isinstance(o, dict) and o.get("winner") is True for o in tokens):
                                    return 0.0
        except Exception:  # noqa: BLE001
            pass

        # 2. Gamma fallback (`closed == True` and exact binary outcomePrices 0/1)
        try:
            g_list = await self._request_json("GET", f"{self.GAMMA_BASE}/markets", params={"condition_ids": cid})
            if isinstance(g_list, list) and g_list:
                gm = g_list[0]
                if isinstance(gm, dict) and bool(gm.get("closed")):
                    raw_tids = gm.get("clobTokenIds")
                    raw_px = gm.get("outcomePrices")
                    tids = json.loads(raw_tids) if isinstance(raw_tids, str) else (raw_tids or [])
                    pxs = json.loads(raw_px) if isinstance(raw_px, str) else (raw_px or [])
                    if isinstance(tids, list) and isinstance(pxs, list) and len(tids) == len(pxs):
                        for cand_tid, cand_px in zip(tids, pxs):
                            if str(cand_tid).strip() == tid:
                                val = float(cand_px)
                                if val >= 0.999:
                                    return 1.0
                                if val <= 0.001:
                                    return 0.0
        except Exception:  # noqa: BLE001
            pass

        return None
