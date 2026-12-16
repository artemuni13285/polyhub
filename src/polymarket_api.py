from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DATA_API_BASE = "https://data-api.polymarket.com/v2"
CLOB_API_BASE = "https://clob.polymarket.com"
GAMMA_API_BASE = "https://gamma-api.polymarket.com"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"


class PolymarketAPIError(RuntimeError):
    """Raised on critical network / 5xx / malformed response errors from Polymarket APIs."""


class PolymarketRateLimitError(PolymarketAPIError):
    """Raised when Polymarket API continues returning HTTP 429 after per-request retries."""

    def __init__(self, message: str, retry_after_sec: float = 5.0) -> None:
        super().__init__(message)
        self.retry_after_sec = max(1.0, float(retry_after_sec))


def parse_end_date_utc(raw_end_date: str | None) -> datetime | None:
    """Parse Polymarket Gamma endDate / end_date_iso into a UTC-aware datetime."""
    if not raw_end_date:
        return None
    s = str(raw_end_date).strip()
    if not s:
        return None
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


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return []
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def parse_market_resolution(
    market: dict[str, Any],
    token_id: str,
    outcome: str = "",
) -> tuple[bool, float | None, str]:
    """Check whether a Polymarket market (CLOB or Gamma schema) is closed and definitively settled.

    Supports both:
      1. CLOB `/markets/{condition_id}` schema (`closed`, `tokens: [{token_id, outcome, price, winner}]`)
      2. Gamma `/markets` schema (`closed`, `clobTokenIds`, `outcomes`, `outcomePrices`, `umaResolutionStatus`)

    Matches strictly by `token_id` first (supporting arbitrary non-binary team outcomes like
    `Celtics`, `Grizzlies`, `Heat`, `FURIA`, etc.), with case-insensitive `outcome` name fallback.
    Returns (is_resolved, settlement_price, note).
    """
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

        # Fallback: definitive settled CLOB token prices (>= 0.99 / <= 0.01)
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
    raw_prices = _parse_json_list(market.get("outcomePrices"))
    token_ids = [str(t).strip() for t in _parse_json_list(market.get("clobTokenIds"))]
    outcomes = [str(o) for o in _parse_json_list(market.get("outcomes"))]

    if len(raw_prices) < 2:
        return False, None, "missing_outcome_prices"

    try:
        prices = [float(p) for p in raw_prices]
    except (TypeError, ValueError):
        return False, None, "unparseable_outcome_prices"

    # Match outcome index strictly by token_id first, then fallback to outcome name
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

    # Definitive binary settlement check: closed=true and prices >= 0.99 / <= 0.01
    is_binary_settled = (
        all((p >= 0.99 or p <= 0.01) for p in prices)
        and any(p >= 0.99 for p in prices)
    )
    if is_binary_settled:
        final_price = 1.0 if prices[idx] >= 0.99 else 0.0
        return True, final_price, f"resolved_binary ({'WIN' if final_price == 1.0 else 'LOSS'})"

    # Handle explicit 50-50 void / canceled resolution if officially resolved by UMA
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
    """Evaluate official resolution across CLOB and Gamma payloads (prefers CLOB winner flag)."""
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


class PolymarketClient:
    """Async read-only HTTP client for Polymarket Data API v2, CLOB, Gamma, and Geoblock."""

    def __init__(
        self,
        timeout: float = 15.0,
        max_retries: int = 2,
        proxy_url: str | None = None,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._proxy_url = (proxy_url or "").strip() or None
        self._client: httpx.AsyncClient | None = None
        self._end_date_cache: dict[str, tuple[float, str | None]] = {}
        self._event_meta_cache: dict[str, tuple[float, tuple[str, str]]] = {}
        self._fee_schedule_cache: dict[str, tuple[float, tuple[float, float]]] = {}

    async def __aenter__(self) -> PolymarketClient:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is None:
            client_kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(self._timeout, connect=10.0),
                "headers": {
                    "User-Agent": "Mozilla/5.0 (compatible; PolySimPaperBot/1.0)",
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
            raise RuntimeError("PolymarketClient is not started. Call start() first.")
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
                    raw_ra = resp.headers.get("Retry-After")
                    try:
                        retry_after = float(raw_ra) if raw_ra is not None else 1.5 * (attempt + 1)
                    except (TypeError, ValueError):
                        retry_after = 1.5 * (attempt + 1)
                    retry_after = max(0.5, min(retry_after, 10.0))
                    if attempt < self._max_retries:
                        logger.warning(
                            "HTTP 429 rate-limit on %s (attempt %d/%d) — backoff %.1fs",
                            url,
                            attempt + 1,
                            self._max_retries + 1,
                            retry_after,
                        )
                        await asyncio.sleep(retry_after)
                        continue
                    raise PolymarketRateLimitError(
                        f"HTTP 429 rate-limited on {url}",
                        retry_after_sec=max(retry_after, 5.0),
                    )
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

    # ------------------------------------------------------------------
    # Geoblock
    # ------------------------------------------------------------------
    async def check_geoblock(self) -> dict[str, Any]:
        data = await self._get_json(GEOBLOCK_URL)
        if not isinstance(data, dict):
            raise PolymarketAPIError(f"Unexpected geoblock response: {type(data)}")
        return {
            "blocked": bool(data.get("blocked", False)),
            "ip": str(data.get("ip", "unknown")),
            "country": str(data.get("country", "unknown")),
            "region": str(data.get("region", "")),
        }

    # ------------------------------------------------------------------
    # Data API v2 (https://data-api.polymarket.com/v2/...)
    # ------------------------------------------------------------------
    async def get_leaderboard(
        self,
        time_period: str = "month",
        category: str = "overall",
        order_by: str = "pnl",
        limit: int = 50,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        params: dict[str, Any]
        if cursor:
            params = {"cursor": cursor}
        else:
            params = {
                "time_period": time_period,
                "category": category,
                "order_by": order_by,
                "limit": limit,
            }
        payload = await self._get_json(f"{DATA_API_BASE}/leaderboard", params=params)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise PolymarketAPIError(f"Unexpected v2/leaderboard schema: {str(payload)[:200]}")
        pagination = payload.get("pagination") or {}
        next_cursor = pagination.get("next_cursor") if pagination.get("has_more") else None
        return payload["data"], next_cursor

    async def get_user_activity(
        self,
        user: str,
        activity_type: str | None = "TRADE",
        limit: int = 100,
        start: int | None = None,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        params: dict[str, Any]
        if cursor:
            params = {"cursor": cursor}
        else:
            params = {"user": user.lower(), "limit": limit}
            if activity_type:
                params["type"] = activity_type
            if start is not None:
                params["start"] = int(start)
        payload = await self._get_json(f"{DATA_API_BASE}/activity", params=params)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise PolymarketAPIError(f"Unexpected v2/activity schema: {str(payload)[:200]}")
        pagination = payload.get("pagination") or {}
        next_cursor = pagination.get("next_cursor") if pagination.get("has_more") else None
        return payload["data"], next_cursor

    async def get_user_positions(
        self,
        user: str,
        status: str | None = None,
        condition_id: str | None = None,
        limit: int = 500,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        params: dict[str, Any]
        if cursor:
            params = {"cursor": cursor}
        else:
            params = {"user": user.lower(), "limit": limit}
            if status:
                params["status"] = status
            if condition_id:
                params["condition_id"] = condition_id
        payload = await self._get_json(f"{DATA_API_BASE}/positions", params=params)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise PolymarketAPIError(f"Unexpected v2/positions schema: {str(payload)[:200]}")
        pagination = payload.get("pagination") or {}
        next_cursor = pagination.get("next_cursor") if pagination.get("has_more") else None
        return payload["data"], next_cursor

    # ------------------------------------------------------------------
    # CLOB API (https://clob.polymarket.com/book)
    # ------------------------------------------------------------------
    async def get_orderbook(self, token_id: str) -> dict[str, Any] | None:
        """Fetch live CLOB orderbook. Returns None if HTTP 404 (book removed/closed)."""
        payload = await self._get_json(
            f"{CLOB_API_BASE}/book",
            params={"token_id": str(token_id)},
            allow_404=True,
        )
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise PolymarketAPIError(f"Unexpected CLOB /book response: {type(payload)}")
        return payload

    async def get_clob_market(self, condition_id: str) -> dict[str, Any] | None:
        """Fetch market metadata & official winner flags from CLOB /markets/{condition_id}."""
        cid = (condition_id or "").strip()
        if not cid:
            return None
        payload = await self._get_json(
            f"{CLOB_API_BASE}/markets/{cid}",
            allow_404=True,
        )
        if payload is None:
            return None
        if not isinstance(payload, dict):
            raise PolymarketAPIError(f"Unexpected CLOB /markets response: {type(payload)}")
        return payload

    # ------------------------------------------------------------------
    # Gamma API (https://gamma-api.polymarket.com/markets)
    # ------------------------------------------------------------------
    async def get_market_by_condition(
        self,
        condition_id: str,
        include_closed: bool = True,
    ) -> dict[str, Any] | None:
        """Fetch market from Gamma API. Automatically retries with closed=true for settled markets."""
        cid_low = condition_id.lower()
        queries: list[dict[str, str]] = [{"condition_ids": condition_id}]
        if include_closed:
            queries.append({"condition_ids": condition_id, "closed": "true"})

        for params in queries:
            payload = await self._get_json(
                f"{GAMMA_API_BASE}/markets",
                params=params,
            )
            if not isinstance(payload, list):
                raise PolymarketAPIError(f"Unexpected Gamma /markets response: {type(payload)}")
            for m in payload:
                if isinstance(m, dict) and str(m.get("conditionId", "")).lower() == cid_low:
                    return m
            if payload and isinstance(payload[0], dict):
                return payload[0]
        return None

    async def get_market_end_date(self, condition_id: str, cache_ttl_sec: float = 1800.0) -> str | None:
        """Fetch and cache a market's Gamma endDate / end_date_iso (plus event metadata) by condition_id."""
        cid = (condition_id or "").strip().lower()
        if not cid:
            return None
        now = time.monotonic()
        cached = self._end_date_cache.get(cid)
        if cached is not None and (now - cached[0]) < cache_ttl_sec:
            return cached[1]

        market = await self.get_market_by_condition(condition_id)
        end_date: str | None = None
        event_slug = ""
        neg_risk_id = ""
        fee_rate = 0.01
        fee_exp = 1.0
        if isinstance(market, dict):
            raw = market.get("endDate") or market.get("endDateIso") or market.get("end_date_iso")
            if raw:
                end_date = str(raw).strip()
            events = market.get("events")
            if isinstance(events, list):
                for item in events:
                    if isinstance(item, dict):
                        s = str(item.get("slug") or "").strip().lower()
                        if s:
                            event_slug = s
                            break
            if not event_slug:
                event_slug = str(market.get("eventSlug") or market.get("event_slug") or "").strip().lower()
            neg_risk_id = str(market.get("negRiskMarketID") or market.get("neg_risk_market_id") or "").strip().lower()
            fs = market.get("feeSchedule")
            if isinstance(fs, dict):
                try:
                    if fs.get("rate") is not None:
                        fee_rate = max(0.0, float(fs["rate"]))
                    if fs.get("exponent") is not None:
                        fee_exp = max(0.5, float(fs["exponent"]))
                except (TypeError, ValueError):
                    pass
            elif market.get("feesEnabled") is False:
                fee_rate = 0.0
        self._end_date_cache[cid] = (now, end_date)
        self._event_meta_cache[cid] = (now, (event_slug, neg_risk_id))
        self._fee_schedule_cache[cid] = (now, (fee_rate, fee_exp))
        return end_date

    async def get_market_event_meta(
        self,
        condition_id: str,
        cache_ttl_sec: float = 1800.0,
    ) -> tuple[str, str]:
        """Fetch and cache `(event_slug, neg_risk_market_id)` from Gamma API (shared cache with end_date)."""
        cid = (condition_id or "").strip().lower()
        if not cid:
            return "", ""
        now = time.monotonic()
        cached = self._event_meta_cache.get(cid)
        if cached is not None and (now - cached[0]) < cache_ttl_sec:
            return cached[1]
        await self.get_market_end_date(condition_id, cache_ttl_sec=cache_ttl_sec)
        cached2 = self._event_meta_cache.get(cid)
        return cached2[1] if cached2 is not None else ("", "")

    async def get_market_fee_schedule(
        self,
        condition_id: str,
        cache_ttl_sec: float = 1800.0,
    ) -> tuple[float, float]:
        """Fetch and cache `(rate, exponent)` from Gamma `feeSchedule` (e.g. (0.01, 1.0) crypto, (0.05, 1.0) sports)."""
        cid = (condition_id or "").strip().lower()
        if not cid:
            return 0.01, 1.0
        now = time.monotonic()
        cached = self._fee_schedule_cache.get(cid)
        if cached is not None and (now - cached[0]) < cache_ttl_sec:
            return cached[1]
        await self.get_market_end_date(condition_id, cache_ttl_sec=cache_ttl_sec)
        cached2 = self._fee_schedule_cache.get(cid)
        return cached2[1] if cached2 is not None else (0.01, 1.0)

    async def get_active_markets(self, limit: int = 5) -> list[dict[str, Any]]:
        payload = await self._get_json(
            f"{GAMMA_API_BASE}/markets",
            params={
                "limit": limit,
                "active": "true",
                "closed": "false",
                "order": "volume24hr",
                "ascending": "false",
            },
        )
        if not isinstance(payload, list):
            raise PolymarketAPIError(f"Unexpected Gamma /markets response: {type(payload)}")
        return [m for m in payload if isinstance(m, dict)]
