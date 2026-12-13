"""Polymarket Gamma sports discovery, CLOB orderbook, and two-circuit token_id resolver."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

logger = logging.getLogger("poly_sport.polymarket_api")

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"

SPORT_TO_GAMMA_TAGS: dict[str, tuple[str, ...]] = {
    "nba": ("nba",),
    "nhl": ("nhl",),
    "soccer": ("soccer",),
    "tennis": ("tennis",),
    "ufc": ("ufc", "mma"),
    "cs2": ("cs2", "esports"),
}


@dataclass(frozen=True, slots=True)
class ResolutionInfo:
    resolved: bool
    winning_token_id: str | None = None
    payout_per_share: float | None = None
    source: str = ""
    note: str = ""


class PolymarketClient:
    def __init__(self, timeout_seconds: float = 20.0, proxy_url: str = "") -> None:
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_seconds),
            "headers": {
                "User-Agent": "PolySportValueBot/1.0",
                "Accept-Encoding": "gzip, deflate",
                "Accept": "application/json",
            },
        }
        if proxy_url and proxy_url.strip():
            client_kwargs["proxy"] = proxy_url.strip()
        self.client = httpx.AsyncClient(**client_kwargs)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def fetch_upcoming_sports_events(
        self,
        sports: list[str],
        max_hours_ahead: float = 96.0,
        limit_per_tag: int = 40,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Fetch active upcoming sports events from Gamma API with mandatory gzip encoding."""
        now = datetime.now(timezone.utc)
        end_min = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_max = (now + timedelta(hours=max_hours_ahead)).strftime("%Y-%m-%dT%H:%M:%SZ")

        seen_event_ids: set[str] = set()
        results: list[tuple[str, dict[str, Any]]] = []

        for sport in sports:
            tags = SPORT_TO_GAMMA_TAGS.get(sport, (sport,))
            for tag in tags:
                params = {
                    "active": "true",
                    "closed": "false",
                    "tag_slug": tag,
                    "end_date_min": end_min,
                    "end_date_max": end_max,
                    "limit": str(limit_per_tag),
                }
                try:
                    resp = await self.client.get(f"{GAMMA_BASE}/events", params=params)
                    resp.raise_for_status()
                    data = resp.json()
                    if not isinstance(data, list):
                        continue
                    for ev in data:
                        if not isinstance(ev, dict):
                            continue
                        eid = str(ev.get("id") or "")
                        if eid and eid in seen_event_ids:
                            continue
                        if eid:
                            seen_event_ids.add(eid)
                        results.append((sport, ev))
                except Exception as exc:
                    logger.warning("Gamma sports fetch failed (tag=%s): %s", tag, exc)

        return results

    async def fetch_orderbook(self, token_id: str) -> dict[str, Any] | None:
        try:
            resp = await self.client.get(f"{CLOB_BASE}/book", params={"token_id": token_id})
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("CLOB book fetch failed for %s: %s", token_id[:12], exc)
            return None

    async def fetch_midpoint(self, token_id: str) -> float | None:
        try:
            resp = await self.client.get(f"{CLOB_BASE}/midpoint", params={"token_id": token_id})
            if resp.status_code != 200:
                return None
            data = resp.json()
            mid = float(data.get("mid"))
            if 0.0 <= mid <= 1.0:
                return mid
        except Exception:
            return None
        return None

    async def check_resolution(self, condition_id: str, token_id: str) -> ResolutionInfo:
        """Two-circuit market resolver strictly by token_id (CLOB primary + Gamma fallback)."""
        # Circuit 1: CLOB /markets/{condition_id}
        try:
            r_clob = await self.client.get(f"{CLOB_BASE}/markets/{condition_id}")
            if r_clob.status_code == 200:
                m = r_clob.json()
                if isinstance(m, dict) and bool(m.get("closed")):
                    tokens = m.get("tokens") or []
                    winner_tid: str | None = None
                    for tok in tokens:
                        if isinstance(tok, dict) and tok.get("winner") is True:
                            winner_tid = str(tok.get("token_id") or "")
                            break
                    if winner_tid:
                        payout = 1.0 if winner_tid == token_id else 0.0
                        return ResolutionInfo(
                            resolved=True,
                            winning_token_id=winner_tid,
                            payout_per_share=payout,
                            source="clob",
                            note="WIN" if payout > 0.5 else "LOSS",
                        )
        except Exception as exc:
            logger.debug("CLOB resolution check error (%s): %s", condition_id[:12], exc)

        # Circuit 2: Gamma /markets?condition_ids=...
        try:
            r_gam = await self.client.get(f"{GAMMA_BASE}/markets", params={"condition_ids": condition_id})
            if r_gam.status_code == 200:
                arr = r_gam.json()
                if isinstance(arr, list) and arr:
                    m = arr[0]
                    if isinstance(m, dict) and bool(m.get("closed")):
                        tids = _parse_json_or_list(m.get("clobTokenIds"))
                        prices = _parse_json_or_list(m.get("outcomePrices"))
                        if len(tids) == len(prices) and tids:
                            for tid, p_raw in zip(tids, prices):
                                try:
                                    pf = float(p_raw)
                                except (TypeError, ValueError):
                                    continue
                                if pf >= 0.999:
                                    payout = 1.0 if str(tid) == token_id else 0.0
                                    return ResolutionInfo(
                                        resolved=True,
                                        winning_token_id=str(tid),
                                        payout_per_share=payout,
                                        source="gamma",
                                        note="WIN" if payout > 0.5 else "LOSS",
                                    )
        except Exception as exc:
            logger.debug("Gamma resolution check error (%s): %s", condition_id[:12], exc)

        return ResolutionInfo(resolved=False)


def _parse_json_or_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []
