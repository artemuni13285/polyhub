from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("poly_dashboard.settlement")

TOMSK_TZ = ZoneInfo("Asia/Tomsk")
GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
CACHE_TTL_POSITIVE_SEC = 45 * 60  # 45 minutes
CACHE_TTL_NEGATIVE_SEC = 15 * 60  # 15 minutes


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    # Date-only ISO string (e.g. "2026-12-12") -> end of UTC day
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


def fmt_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_tomsk_iso(dt: datetime) -> str:
    return dt.astimezone(TOMSK_TZ).isoformat(timespec="seconds")


def build_non_weather_settlement(
    end_date_raw: str | None,
    *,
    source: str = "gamma_api",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    end_dt = parse_iso_utc(end_date_raw)
    if end_dt is None:
        return {
            "phase": "unknown",
            "source": "unknown",
            "market_end_utc": None,
            "resolve_start_utc": None,
            "resolve_end_utc": None,
            "market_end_tomsk": None,
            "resolve_start_tomsk": None,
            "resolve_end_tomsk": None,
            "local_timezone": None,
            "local_end_str": None,
            "seconds_to_market_end": None,
            "seconds_to_resolve_start": None,
            "is_within_24h": False,
        }

    resolve_start = end_dt
    resolve_end = end_dt + timedelta(hours=2)
    phase = "awaiting_oracle" if now >= end_dt else "in_progress"
    sec_to_end = int((end_dt - now).total_seconds())
    is_within_24h = phase == "awaiting_oracle" or (0 <= sec_to_end <= 86400)

    return {
        "phase": phase,
        "source": source,
        "market_end_utc": fmt_utc_iso(end_dt),
        "resolve_start_utc": fmt_utc_iso(resolve_start),
        "resolve_end_utc": fmt_utc_iso(resolve_end),
        "market_end_tomsk": fmt_tomsk_iso(end_dt),
        "resolve_start_tomsk": fmt_tomsk_iso(resolve_start),
        "resolve_end_tomsk": fmt_tomsk_iso(resolve_end),
        "local_timezone": "UTC",
        "local_end_str": end_dt.strftime("%Y-%m-%d %H:%M UTC"),
        "seconds_to_market_end": sec_to_end,
        "seconds_to_resolve_start": sec_to_end,
        "is_within_24h": is_within_24h,
    }


def refresh_settlement_phase(
    settlement: dict[str, Any] | None,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Recompute live phase & countdown seconds from UTC timestamps without external calls."""
    now = now_utc or datetime.now(timezone.utc)
    if not settlement or not settlement.get("market_end_utc"):
        return settlement or build_non_weather_settlement(None, now_utc=now)

    end_dt = parse_iso_utc(settlement.get("market_end_utc"))
    if end_dt is None:
        return settlement

    res_start_dt = parse_iso_utc(settlement.get("resolve_start_utc")) or end_dt
    phase = "awaiting_oracle" if now >= end_dt else "in_progress"
    sec_to_end = int((end_dt - now).total_seconds())
    sec_to_res = int((res_start_dt - now).total_seconds())
    updated = dict(settlement)
    updated["phase"] = phase
    updated["seconds_to_market_end"] = sec_to_end
    updated["seconds_to_resolve_start"] = sec_to_res
    updated["is_within_24h"] = phase == "awaiting_oracle" or (0 <= sec_to_end <= 86400)
    if not updated.get("market_end_tomsk"):
        updated["market_end_tomsk"] = fmt_tomsk_iso(end_dt)
    if not updated.get("resolve_start_tomsk") and res_start_dt:
        updated["resolve_start_tomsk"] = fmt_tomsk_iso(res_start_dt)
    res_end_dt = parse_iso_utc(settlement.get("resolve_end_utc"))
    if not updated.get("resolve_end_tomsk") and res_end_dt:
        updated["resolve_end_tomsk"] = fmt_tomsk_iso(res_end_dt)
    return updated


def settlement_sort_key(pos: dict[str, Any]) -> tuple[int, float, int]:
    """Sort nearest settlements first: awaiting_oracle -> in_progress (soonest) -> unknown."""
    s = pos.get("settlement") or {}
    phase = s.get("phase") or "unknown"
    end_dt = parse_iso_utc(s.get("market_end_utc"))
    ts = end_dt.timestamp() if end_dt is not None else float("inf")
    if phase == "awaiting_oracle":
        return (0, ts, int(pos.get("id") or 0))
    if phase == "in_progress":
        return (1, ts, int(pos.get("id") or 0))
    return (2, float("inf"), int(pos.get("id") or 0))


def pick_next_settlement(open_positions: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not open_positions:
        return None
    nearest = min(open_positions, key=settlement_sort_key)
    s = nearest.get("settlement") or {}
    crypto_short = (
        f"{nearest.get('asset')} {nearest.get('strike_label')}"
        if nearest.get("asset") and nearest.get("strike_label")
        else None
    )
    short_label = (
        nearest.get("city")
        or crypto_short
        or nearest.get("market_question")
        or nearest.get("question")
        or nearest.get("market_label")
        or "Позиция"
    )
    return {
        "position_id": nearest.get("id"),
        "label": str(short_label),
        "market_label": str(nearest.get("market_label") or short_label),
        "outcome": str(nearest.get("outcome") or ""),
        "phase": s.get("phase", "unknown"),
        "market_end_utc": s.get("market_end_utc"),
        "resolve_start_utc": s.get("resolve_start_utc"),
        "resolve_end_utc": s.get("resolve_end_utc"),
        "market_end_tomsk": s.get("market_end_tomsk"),
        "resolve_start_tomsk": s.get("resolve_start_tomsk"),
        "resolve_end_tomsk": s.get("resolve_end_tomsk"),
        "local_timezone": s.get("local_timezone"),
        "seconds_to_market_end": s.get("seconds_to_market_end"),
    }


async def _default_gamma_fetcher(condition_ids: list[str]) -> dict[str, str | None]:
    """Fetch endDate from public Polymarket Gamma API for condition_ids (active + closed fallback)."""
    results: dict[str, str | None] = {cid.lower(): None for cid in condition_ids}
    if not condition_ids:
        return results

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(8.0, connect=4.0),
        headers={"User-Agent": "PolyHubLocal/1.0"},
    ) as client:

        async def _query_one(cid: str) -> tuple[str, str | None]:
            for extra in ({}, {"closed": "true"}):
                try:
                    params = {"condition_ids": cid, **extra}
                    resp = await client.get(GAMMA_MARKETS_URL, params=params)
                    if resp.status_code != 200:
                        continue
                    items = resp.json()
                    if isinstance(items, list) and items:
                        m = items[0]
                        if isinstance(m, dict):
                            end_val = m.get("endDate") or m.get("endDateIso")
                            if end_val:
                                return cid.lower(), str(end_val)
                except Exception as exc:
                    logger.debug("Gamma lookup error for %s: %s", cid, exc)
            return cid.lower(), None

        sem = asyncio.Semaphore(6)

        async def _guarded(cid: str) -> tuple[str, str | None]:
            async with sem:
                return await _query_one(cid)

        fetched = await asyncio.gather(*(_guarded(cid) for cid in condition_ids))
        for k, v in fetched:
            results[k] = v
    return results


class GammaSettlementCache:
    """In-memory TTL cache for Polymarket Gamma API endDate lookups (avoids slowing down SSH)."""

    def __init__(
        self,
        fetcher: Callable[[list[str]], Awaitable[dict[str, str | None]]] = _default_gamma_fetcher,
        positive_ttl_sec: int = CACHE_TTL_POSITIVE_SEC,
        negative_ttl_sec: int = CACHE_TTL_NEGATIVE_SEC,
    ) -> None:
        self._fetcher = fetcher
        self._positive_ttl = positive_ttl_sec
        self._negative_ttl = negative_ttl_sec
        self._cache: dict[str, tuple[str | None, float]] = {}
        self._lock = asyncio.Lock()

    async def resolve_end_dates(self, condition_ids: list[str]) -> dict[str, str | None]:
        now = time.time()
        unique = sorted({c.strip().lower() for c in condition_ids if c and c.strip()})
        resolved: dict[str, str | None] = {}
        missing: list[str] = []

        for cid in unique:
            cached = self._cache.get(cid)
            if cached is not None and cached[1] > now:
                resolved[cid] = cached[0]
            else:
                missing.append(cid)

        if missing:
            async with self._lock:
                # Re-check inside lock
                still_missing: list[str] = []
                now2 = time.time()
                for cid in missing:
                    cached = self._cache.get(cid)
                    if cached is not None and cached[1] > now2:
                        resolved[cid] = cached[0]
                    else:
                        still_missing.append(cid)

                if still_missing:
                    try:
                        fetched = await self._fetcher(still_missing)
                    except Exception as exc:
                        logger.warning("Gamma API enrichment failed: %s", exc)
                        fetched = {cid: None for cid in still_missing}

                    exp_pos = time.time() + self._positive_ttl
                    exp_neg = time.time() + self._negative_ttl
                    for cid in still_missing:
                        val = fetched.get(cid)
                        self._cache[cid] = (val, exp_pos if val else exp_neg)
                        resolved[cid] = val

        return resolved

    async def enrich_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Enrich unknown non-weather open positions via Gamma API and refresh live phases."""
        now = now_utc or datetime.now(timezone.utc)
        bots = snapshot.get("bots") or []
        all_open = snapshot.get("open_positions") or []

        # Collect condition_ids that need Gamma lookup
        need_gamma: list[str] = []
        for pos in all_open:
            s = pos.get("settlement") or {}
            if s.get("phase", "unknown") == "unknown" and pos.get("condition_id"):
                need_gamma.append(str(pos["condition_id"]))
        for bot in bots:
            for pos in bot.get("open_positions") or []:
                s = pos.get("settlement") or {}
                if s.get("phase", "unknown") == "unknown" and pos.get("condition_id"):
                    need_gamma.append(str(pos["condition_id"]))

        gamma_dates = await self.resolve_end_dates(need_gamma) if need_gamma else {}

        def _update_pos(pos: dict[str, Any]) -> None:
            s = pos.get("settlement")
            cid = str(pos.get("condition_id") or "").lower()
            if (not s or s.get("phase", "unknown") == "unknown") and cid and gamma_dates.get(cid):
                pos["settlement"] = build_non_weather_settlement(
                    gamma_dates[cid], source="gamma_api", now_utc=now
                )
            else:
                pos["settlement"] = refresh_settlement_phase(s, now_utc=now)

        for pos in all_open:
            _update_pos(pos)

        for bot in bots:
            b_open = bot.get("open_positions") or []
            for pos in b_open:
                _update_pos(pos)
            bot["next_settlement"] = pick_next_settlement(b_open)

        return snapshot
