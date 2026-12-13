"""Sharp bookmaker odds client supporting Pinnacle Guest API and The Odds API.

STRICT POLICY: NEVER fabricate or synthesize fake/mock odds. When Pinnacle Guest API is
geoblocked/Cloudflare-gated (HTTP 403) and ODDS_API_KEY is not configured, report the block
cleanly so sim_poly_sport enters safe standby mode.
"""

from __future__ import annotations

import logging
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from .config import mask_proxy_url
from .devig import american_to_decimal
from .matcher import SharpEvent, _parse_iso_utc

logger = logging.getLogger("poly_sport.odds_client")

PINNACLE_GUEST_BASE = "https://guest.api.arcadia.pinnacle.com/0.1"
PINNACLE_SPORT_IDS: dict[str, int] = {
    "nba": 4,
    "nhl": 19,
    "soccer": 29,
    "tennis": 33,
    "ufc": 22,
    "cs2": 12,
}

THE_ODDS_API_BASE = "https://api.the-odds-api.com/v4"
THE_ODDS_API_SPORT_KEYS: dict[str, tuple[str, ...]] = {
    "nba": ("basketball_nba",),
    "nhl": ("icehockey_nhl",),
    "soccer": (
        "soccer_epl",
        "soccer_spain_la_liga",
        "soccer_uefa_champs_league",
        "soccer_germany_bundesliga",
        "soccer_italy_serie_a",
        "soccer_france_ligue_one",
    ),
    "ufc": ("mma_mixed_martial_arts",),
}


@dataclass(slots=True)
class OddsFetchReport:
    ok: bool
    provider_used: str
    status: str  # "ok" | "pinnacle_blocked_403_awaiting_key" | "missing_odds_api_key" | "http_error"
    events: list[SharpEvent] = field(default_factory=list)
    error_detail: str = ""
    requests_remaining: int | None = None
    fetched_at_utc: str = ""
    from_cache: bool = False


class SharpOddsClient:
    def __init__(
        self,
        provider: str = "pinnacle_guest",
        odds_api_key: str = "",
        the_odds_api_bookmakers: list[str] | None = None,
        cache_ttl_seconds: int = 180,
        timeout_seconds: float = 20.0,
        proxy_url: str = "",
    ) -> None:
        self.provider = provider
        self.odds_api_key = odds_api_key.strip()
        self.bookmakers = the_odds_api_bookmakers or ["pinnacle", "betfair_ex_eu", "lowvig"]
        self.cache_ttl_seconds = max(30, int(cache_ttl_seconds))
        self.proxy_url = proxy_url.strip()
        self._proxy_masked = mask_proxy_url(self.proxy_url)
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_seconds),
            "headers": {
                "User-Agent": "Mozilla/5.0 (compatible; PolySportValueBot/1.0)",
                "Accept": "application/json",
            },
        }
        if self.proxy_url:
            client_kwargs["proxy"] = self.proxy_url
        self.client = httpx.AsyncClient(**client_kwargs)
        self._cache_ts: float = 0.0
        self._cached_report: OddsFetchReport | None = None

    def _sanitize_err(self, msg: str) -> str:
        if self.proxy_url:
            return msg.replace(self.proxy_url, self._proxy_masked or "***")
        return msg

    async def aclose(self) -> None:
        await self.client.aclose()

    async def fetch_sharp_events(
        self,
        sports: list[str],
        force_refresh: bool = False,
    ) -> OddsFetchReport:
        now = time.monotonic()
        if (
            not force_refresh
            and self._cached_report is not None
            and (now - self._cache_ts) < self.cache_ttl_seconds
        ):
            cached = self._cached_report
            return OddsFetchReport(
                ok=cached.ok,
                provider_used=cached.provider_used,
                status=cached.status,
                events=list(cached.events),
                error_detail=cached.error_detail,
                requests_remaining=cached.requests_remaining,
                fetched_at_utc=cached.fetched_at_utc,
                from_cache=True,
            )

        if self.provider == "the_odds_api":
            report = await self._fetch_from_the_odds_api(sports)
        else:
            report = await self._fetch_from_pinnacle_guest(sports)
            # Clean optional fallback to The Odds API ONLY if user provided a real ODDS_API_KEY
            if not report.ok and report.status == "pinnacle_blocked_403_awaiting_key" and self.odds_api_key:
                logger.info("Pinnacle Guest API returned 403; falling back to The Odds API with configured key.")
                report = await self._fetch_from_the_odds_api(sports)

        self._cache_ts = time.monotonic()
        self._cached_report = report
        return report

    async def _fetch_from_pinnacle_guest(self, sports: list[str]) -> OddsFetchReport:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        events: list[SharpEvent] = []
        blocked_403 = False
        last_err = ""

        for sport in sports:
            sport_id = PINNACLE_SPORT_IDS.get(sport)
            if sport_id is None:
                continue
            try:
                r_m = await self.client.get(f"{PINNACLE_GUEST_BASE}/sports/{sport_id}/matchups")
                if r_m.status_code == 403:
                    blocked_403 = True
                    last_err = f"Pinnacle Guest API HTTP 403 (Cloudflare / geoblock on sport={sport})"
                    break
                r_m.raise_for_status()
                matchups = r_m.json()

                r_s = await self.client.get(f"{PINNACLE_GUEST_BASE}/sports/{sport_id}/markets/straight")
                if r_s.status_code == 403:
                    blocked_403 = True
                    last_err = f"Pinnacle Guest API HTTP 403 on markets/straight (sport={sport})"
                    break
                r_s.raise_for_status()
                markets = r_s.json()
                events.extend(parse_pinnacle_guest_payload(sport, matchups, markets))
            except httpx.HTTPError as exc:
                last_err = self._sanitize_err(f"pinnacle_http_error({sport}): {exc}")
                logger.warning(last_err)
            except Exception as exc:
                last_err = self._sanitize_err(f"pinnacle_parse_error({sport}): {exc}")
                logger.warning(last_err)

        if blocked_403:
            return OddsFetchReport(
                ok=False,
                provider_used="pinnacle_guest",
                status="pinnacle_blocked_403_awaiting_key",
                events=[],
                error_detail=last_err or "Pinnacle Guest API returned HTTP 403 (Cloudflare anti-bot gate)",
                fetched_at_utc=now_iso,
            )

        if not events and last_err:
            return OddsFetchReport(
                ok=False,
                provider_used="pinnacle_guest",
                status="http_error",
                events=[],
                error_detail=last_err,
                fetched_at_utc=now_iso,
            )

        return OddsFetchReport(
            ok=True,
            provider_used="pinnacle_guest",
            status="ok",
            events=events,
            fetched_at_utc=now_iso,
        )

    async def _fetch_from_the_odds_api(self, sports: list[str]) -> OddsFetchReport:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not self.odds_api_key:
            return OddsFetchReport(
                ok=False,
                provider_used="the_odds_api",
                status="missing_odds_api_key",
                events=[],
                error_detail="ODDS_API_KEY is not configured",
                fetched_at_utc=now_iso,
            )

        events: list[SharpEvent] = []
        remaining: int | None = None
        last_err = ""
        bookmakers_csv = ",".join(self.bookmakers)

        for sport in sports:
            sport_keys = THE_ODDS_API_SPORT_KEYS.get(sport, ())
            for skey in sport_keys:
                url = f"{THE_ODDS_API_BASE}/sports/{skey}/odds/"
                params = {
                    "apiKey": self.odds_api_key,
                    "regions": "eu,us",
                    "markets": "h2h",
                    "oddsFormat": "decimal",
                    "bookmakers": bookmakers_csv,
                }
                try:
                    resp = await self.client.get(url, params=params)
                    rem_hdr = resp.headers.get("x-requests-remaining")
                    if rem_hdr and rem_hdr.isdigit():
                        remaining = int(rem_hdr)
                    if resp.status_code in (401, 403, 429):
                        last_err = f"The Odds API HTTP {resp.status_code} ({skey})"
                        logger.warning(last_err)
                        break
                    if resp.status_code == 404:
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    if isinstance(payload, list):
                        events.extend(parse_the_odds_api_payload(sport, skey, payload, self.bookmakers))
                except Exception as exc:
                    last_err = f"the_odds_api_error({skey}): {exc}"
                    logger.warning(last_err)

        ok = len(events) > 0 or not last_err
        return OddsFetchReport(
            ok=ok,
            provider_used="the_odds_api",
            status="ok" if ok else "http_error",
            events=events,
            error_detail=last_err,
            requests_remaining=remaining,
            fetched_at_utc=now_iso,
        )


def parse_pinnacle_guest_payload(
    sport: str,
    matchups: Any,
    markets: Any,
) -> list[SharpEvent]:
    """Parse Pinnacle Arcadia Guest API /matchups + /markets/straight into SharpEvent objects."""
    if not isinstance(matchups, list) or not isinstance(markets, list):
        return []

    by_id: dict[int, dict[str, Any]] = {}
    for m in matchups:
        if not isinstance(m, dict):
            continue
        if m.get("type") != "matchup" or m.get("isLive") is True:
            continue
        mid = m.get("id")
        if mid is not None:
            by_id[int(mid)] = m

    out: list[SharpEvent] = []
    seen_ids: set[int] = set()

    for mk in markets:
        if not isinstance(mk, dict):
            continue
        if mk.get("type") != "moneyline" or mk.get("period") != 0 or mk.get("isAlternate") is True:
            continue
        mid = mk.get("matchupId")
        if mid is None or int(mid) not in by_id or int(mid) in seen_ids:
            continue

        mu = by_id[int(mid)]
        start_dt = _parse_iso_utc(mu.get("startTime"))
        if start_dt is None:
            continue
        parts = mu.get("participants") or []
        home_name = ""
        away_name = ""
        for p in parts:
            align = str(p.get("alignment") or "").lower()
            if align == "home":
                home_name = str(p.get("name") or "").strip()
            elif align == "away":
                away_name = str(p.get("name") or "").strip()
        if not home_name or not away_name:
            continue

        prices = mk.get("prices") or []
        odd_home: float | None = None
        odd_away: float | None = None
        odd_draw: float | None = None
        for pr in prices:
            desig = str(pr.get("designation") or "").lower()
            raw_price = pr.get("price")
            if raw_price is None:
                continue
            try:
                dec = american_to_decimal(raw_price)
            except ValueError:
                continue
            if desig == "home":
                odd_home = dec
            elif desig == "away":
                odd_away = dec
            elif desig == "draw":
                odd_draw = dec

        if odd_home is None or odd_away is None:
            continue

        league_obj = mu.get("league") or {}
        league_name = str(league_obj.get("name") or sport.upper())
        is_3way = odd_draw is not None
        out.append(
            SharpEvent(
                event_id=f"pin:{mid}",
                sport=sport,
                league=league_name,
                home_team=home_name,
                away_team=away_name,
                start_time_utc=start_dt,
                bookmaker="pinnacle",
                odds_home=odd_home,
                odds_away=odd_away,
                odds_draw=odd_draw,
                is_three_way=is_3way,
            )
        )
        seen_ids.add(int(mid))

    return out


def parse_the_odds_api_payload(
    sport: str,
    league_key: str,
    payload: list[dict[str, Any]],
    preferred_bookmakers: list[str] | None = None,
) -> list[SharpEvent]:
    """Parse The Odds API v4 h2h decimal response, preferring Pinnacle or sharp consensus."""
    pref = preferred_bookmakers or ["pinnacle", "betfair_ex_eu", "lowvig"]
    out: list[SharpEvent] = []

    for ev in payload:
        if not isinstance(ev, dict):
            continue
        ev_id = str(ev.get("id") or "")
        home = str(ev.get("home_team") or "").strip()
        away = str(ev.get("away_team") or "").strip()
        start_dt = _parse_iso_utc(ev.get("commence_time"))
        if not ev_id or not home or not away or start_dt is None:
            continue

        bookmakers = ev.get("bookmakers") or []
        if not isinstance(bookmakers, list) or not bookmakers:
            continue

        # Collect sharp lines keyed by bookmaker
        lines_by_book: dict[str, tuple[float, float, float | None]] = {}
        for bm in bookmakers:
            bkey = str(bm.get("key") or "").lower()
            if pref and bkey not in pref:
                continue
            h2h = next((m for m in (bm.get("markets") or []) if m.get("key") == "h2h"), None)
            if not h2h:
                continue
            oh = oa = od = None
            for o in h2h.get("outcomes") or []:
                oname = str(o.get("name") or "").strip()
                price = o.get("price")
                if price is None:
                    continue
                try:
                    pval = float(price)
                except (TypeError, ValueError):
                    continue
                if pval <= 1.0001:
                    continue
                if oname.lower() == home.lower():
                    oh = pval
                elif oname.lower() == away.lower():
                    oa = pval
                elif oname.lower() in ("draw", "tie"):
                    od = pval
            if oh is not None and oa is not None:
                lines_by_book[bkey] = (oh, oa, od)

        if not lines_by_book:
            continue

        if "pinnacle" in lines_by_book:
            oh, oa, od = lines_by_book["pinnacle"]
            book_label = "pinnacle"
        else:
            # Median consensus across sharp books
            oh = statistics.median(v[0] for v in lines_by_book.values())
            oa = statistics.median(v[1] for v in lines_by_book.values())
            draws = [v[2] for v in lines_by_book.values() if v[2] is not None]
            od = statistics.median(draws) if len(draws) == len(lines_by_book) else None
            book_label = "+".join(sorted(lines_by_book.keys()))

        out.append(
            SharpEvent(
                event_id=f"oddsapi:{ev_id}",
                sport=sport,
                league=str(ev.get("sport_title") or league_key),
                home_team=home,
                away_team=away,
                start_time_utc=start_dt,
                bookmaker=book_label,
                odds_home=oh,
                odds_away=oa,
                odds_draw=od,
                is_three_way=(od is not None),
            )
        )

    return out
