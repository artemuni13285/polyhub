"""Sharp bookmaker odds client supporting Pinnacle Guest API, PS3838 mirror, Matchbook exchange, and The Odds API.

STRICT POLICY: NEVER fabricate or synthesize fake/mock odds.
Primary feed: Pinnacle Arcadia Guest API (via configured proxy, with polite pacing and
maintenance/backoff detection). When Pinnacle Arcadia returns HTTP 503 MAINTENANCE or
403/http_error, automatically fail over to real live sharp feeds:
  1) Pinnacle's official PS3838 mirror (identical Pinnacle lines & sport IDs)
  2) Matchbook sharp betting exchange (strict two-sided liquid back/lay filter, covering NBA/NHL/etc.)
  3) The Odds API (only if ODDS_API_KEY is configured)
If all real sharp feeds are unavailable, report cleanly so sim_poly_sport enters safe standby mode.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from .config import mask_proxy_url
from .devig import american_to_decimal
from .matcher import SharpEvent, _parse_iso_utc, entities_match

logger = logging.getLogger("poly_sport.odds_client")

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PINNACLE_GUEST_BASE = "https://guest.api.arcadia.pinnacle.com/0.1"
PINNACLE_APP_CONFIG_URL = "https://www.pinnacle.com/config/app.json"
PINNACLE_PS3838_EVENTS_URL = "https://www.ps3838.com/sports-service/sv/compact/events"
MATCHBOOK_EVENTS_URL = "https://api.matchbook.com/edge/rest/events"

PINNACLE_SPORT_IDS: dict[str, int] = {
    "nba": 4,
    "nhl": 19,
    "soccer": 29,
    "tennis": 33,
    "ufc": 22,
    "cs2": 12,
}

MATCHBOOK_SPORT_IDS: dict[str, int] = {
    "nba": 4,
    "nhl": 6,
    "soccer": 15,
    "tennis": 9,
    "ufc": 126,
    "cs2": 123,
}

ARCADIA_MAINTENANCE_COOLDOWN_SEC = 900.0  # 15 min cooldown when Arcadia reports 503 MAINTENANCE
ARCADIA_KEY_TTL_SEC = 21600.0  # 6 hours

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
        request_delay_seconds: float = 0.25,
    ) -> None:
        self.provider = provider
        self.odds_api_key = odds_api_key.strip()
        self.bookmakers = the_odds_api_bookmakers or ["pinnacle", "betfair_ex_eu", "lowvig"]
        self.cache_ttl_seconds = max(30, int(cache_ttl_seconds))
        self.proxy_url = proxy_url.strip()
        self.request_delay_seconds = max(0.0, float(request_delay_seconds))
        self._proxy_masked = mask_proxy_url(self.proxy_url)
        self._device_uuid = str(uuid.uuid4())
        self._arcadia_api_key = ""
        self._arcadia_key_fetched_at = 0.0
        self._arcadia_maintenance_until = 0.0
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_seconds),
            "headers": {
                "User-Agent": BROWSER_USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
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

    async def _ensure_arcadia_api_key(self) -> str:
        """Lazily load Pinnacle's public frontend guest API key from /config/app.json."""
        now = time.monotonic()
        if self._arcadia_api_key and (now - self._arcadia_key_fetched_at) < ARCADIA_KEY_TTL_SEC:
            return self._arcadia_api_key
        try:
            resp = await self.client.get(PINNACLE_APP_CONFIG_URL)
            if resp.status_code == 200:
                cfg = resp.json()
                key = str(((cfg.get("api") or {}).get("haywire") or {}).get("apiKey") or "").strip()
                if key:
                    self._arcadia_api_key = key
                    self._arcadia_key_fetched_at = now
        except Exception as exc:
            logger.debug("Could not refresh Pinnacle public app.json key: %s", self._sanitize_err(str(exc)))
        return self._arcadia_api_key

    async def _get_with_retry(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = 1,
    ) -> httpx.Response:
        """GET with polite single retry on transient 429/500/502/504 (never hammers 403 or 503 MAINTENANCE)."""
        attempt = 0
        while True:
            resp = await self.client.get(url, params=params, headers=headers)
            if resp.status_code == 503 and "MAINTENANCE" in resp.text.upper():
                return resp
            if resp.status_code in (429, 500, 502, 504) and attempt < max_retries:
                attempt += 1
                retry_after = resp.headers.get("retry-after", "")
                delay = 1.5 * attempt
                if retry_after.isdigit():
                    delay = min(5.0, max(1.0, float(retry_after)))
                await asyncio.sleep(delay)
                continue
            return resp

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
            if not force_refresh and now < self._arcadia_maintenance_until:
                remaining_m = max(1, int((self._arcadia_maintenance_until - now) / 60))
                logger.info(
                    "Pinnacle Arcadia in maintenance cooldown (%dm left); using PS3838+Matchbook sharp failover.",
                    remaining_m,
                )
                arcadia_report = OddsFetchReport(
                    ok=False,
                    provider_used="pinnacle_guest",
                    status="http_error",
                    events=[],
                    error_detail="Pinnacle Arcadia 503 MAINTENANCE (cooldown active)",
                    fetched_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                )
            else:
                arcadia_report = await self._fetch_from_pinnacle_guest(sports)

            if arcadia_report.ok:
                report = arcadia_report
            else:
                # Tier 2 real live sharp failover: Pinnacle PS3838 official mirror + Matchbook sharp exchange
                failover = await self._fetch_from_pinnacle_mirror_and_exchange(sports)
                if failover.ok:
                    logger.info(
                        "Pinnacle Arcadia unavailable (%s); failover to %s succeeded with %d sharp events.",
                        arcadia_report.error_detail or arcadia_report.status,
                        failover.provider_used,
                        len(failover.events),
                    )
                    report = failover
                elif self.odds_api_key:
                    logger.info(
                        "Pinnacle Arcadia and mirror failover unavailable (%s); falling back to The Odds API.",
                        arcadia_report.status,
                    )
                    report = await self._fetch_from_the_odds_api(sports)
                else:
                    report = arcadia_report

        self._cache_ts = time.monotonic()
        self._cached_report = report
        return report

    async def _fetch_from_pinnacle_guest(self, sports: list[str]) -> OddsFetchReport:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        events: list[SharpEvent] = []
        blocked_403 = False
        maintenance_503 = False
        last_err = ""

        api_key = await self._ensure_arcadia_api_key()
        arcadia_headers: dict[str, str] = {
            "Accept": "application/json",
            "Origin": "https://www.pinnacle.com",
            "Referer": "https://www.pinnacle.com/",
            "X-Device-UUID": self._device_uuid,
        }
        if api_key:
            arcadia_headers["X-API-Key"] = api_key

        for idx, sport in enumerate(sports):
            sport_id = PINNACLE_SPORT_IDS.get(sport)
            if sport_id is None:
                continue
            if idx > 0 and self.request_delay_seconds > 0:
                await asyncio.sleep(self.request_delay_seconds)
            try:
                r_m = await self._get_with_retry(
                    f"{PINNACLE_GUEST_BASE}/sports/{sport_id}/matchups",
                    headers=arcadia_headers,
                )
                if r_m.status_code == 403:
                    blocked_403 = True
                    last_err = f"Pinnacle Guest API HTTP 403 (Cloudflare / geoblock on sport={sport})"
                    break
                if r_m.status_code == 503 and "MAINTENANCE" in r_m.text.upper():
                    maintenance_503 = True
                    self._arcadia_maintenance_until = time.monotonic() + ARCADIA_MAINTENANCE_COOLDOWN_SEC
                    last_err = f"Pinnacle Arcadia HTTP 503 MAINTENANCE (sport={sport})"
                    logger.warning("%s — aborting Arcadia loop and entering 15m cooldown.", last_err)
                    break
                r_m.raise_for_status()
                matchups = r_m.json()

                if self.request_delay_seconds > 0:
                    await asyncio.sleep(self.request_delay_seconds)

                r_s = await self._get_with_retry(
                    f"{PINNACLE_GUEST_BASE}/sports/{sport_id}/markets/straight",
                    headers=arcadia_headers,
                )
                if r_s.status_code == 403:
                    blocked_403 = True
                    last_err = f"Pinnacle Guest API HTTP 403 on markets/straight (sport={sport})"
                    break
                if r_s.status_code == 503 and "MAINTENANCE" in r_s.text.upper():
                    maintenance_503 = True
                    self._arcadia_maintenance_until = time.monotonic() + ARCADIA_MAINTENANCE_COOLDOWN_SEC
                    last_err = f"Pinnacle Arcadia HTTP 503 MAINTENANCE on markets/straight (sport={sport})"
                    logger.warning("%s — aborting Arcadia loop and entering 15m cooldown.", last_err)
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

        if maintenance_503 and not events:
            return OddsFetchReport(
                ok=False,
                provider_used="pinnacle_guest",
                status="http_error",
                events=[],
                error_detail=last_err,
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

        self._arcadia_maintenance_until = 0.0
        return OddsFetchReport(
            ok=True,
            provider_used="pinnacle_guest",
            status="ok",
            events=events,
            fetched_at_utc=now_iso,
        )

    async def _fetch_from_pinnacle_mirror_and_exchange(self, sports: list[str]) -> OddsFetchReport:
        """Fetch live sharp pre-match odds from Pinnacle's PS3838 mirror + Matchbook exchange."""
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ps_events: list[SharpEvent] = []
        mb_events: list[SharpEvent] = []
        errors: list[str] = []

        # 1. Pinnacle official mirror (PS3838 compact/events: btg=1, mk=3 = Today+Early pre-match)
        ps_headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.ps3838.com/en/compact/sports",
        }
        for idx, sport in enumerate(sports):
            sp_id = PINNACLE_SPORT_IDS.get(sport)
            if sp_id is None:
                continue
            if idx > 0 and self.request_delay_seconds > 0:
                await asyncio.sleep(self.request_delay_seconds)
            try:
                resp = await self._get_with_retry(
                    PINNACLE_PS3838_EVENTS_URL,
                    params={
                        "sp": sp_id,
                        "mk": 3,
                        "btg": 1,
                        "ot": 1,
                        "o": 1,
                        "l": 3,
                        "c": "EUR",
                        "cl": 3,
                        "g": "QQ==",
                        "more": "false",
                        "me": 0,
                        "tm": 0,
                        "pa": 0,
                    },
                    headers=ps_headers,
                )
                if resp.status_code in (403, 406, 503):
                    errors.append(f"ps3838_http_{resp.status_code}({sport})")
                    continue
                resp.raise_for_status()
                ps_events.extend(parse_ps3838_compact_payload(sport, resp.json()))
            except Exception as exc:
                msg = self._sanitize_err(f"ps3838_error({sport}): {exc}")
                errors.append(msg)
                logger.warning(msg)

        # 2. Matchbook sharp betting exchange (fills NBA, NHL, and supplements other pre-match lines)
        mb_headers = {
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
        }
        for idx, sport in enumerate(sports):
            mb_id = MATCHBOOK_SPORT_IDS.get(sport)
            if mb_id is None:
                continue
            if idx > 0 and self.request_delay_seconds > 0:
                await asyncio.sleep(self.request_delay_seconds)
            try:
                max_pages = 2 if sport == "soccer" else 1
                for page in range(max_pages):
                    resp = await self._get_with_retry(
                        MATCHBOOK_EVENTS_URL,
                        params={
                            "sport-ids": mb_id,
                            "states": "open",
                            "offset": page * 100,
                            "per-page": 100,
                            "include-prices": "true",
                            "exchange-type": "back-lay",
                            "odds-type": "DECIMAL",
                        },
                        headers=mb_headers,
                    )
                    if resp.status_code in (403, 429, 503):
                        errors.append(f"matchbook_http_{resp.status_code}({sport})")
                        break
                    resp.raise_for_status()
                    payload = resp.json()
                    mb_events.extend(parse_matchbook_payload(sport, payload))
                    total = int(payload.get("total") or 0) if isinstance(payload, dict) else 0
                    if (page + 1) * 100 >= total:
                        break
            except Exception as exc:
                msg = self._sanitize_err(f"matchbook_error({sport}): {exc}")
                errors.append(msg)
                logger.warning(msg)

        combined = deduplicate_sharp_events(ps_events, mb_events)
        if not combined:
            return OddsFetchReport(
                ok=False,
                provider_used="pinnacle_ps3838",
                status="http_error",
                events=[],
                error_detail="; ".join(errors[:3]) or "no sharp events returned by PS3838/Matchbook",
                fetched_at_utc=now_iso,
            )

        has_ps = any(e.bookmaker == "pinnacle_ps3838" for e in combined)
        has_mb = any(e.bookmaker == "matchbook" for e in combined)
        if has_ps and has_mb:
            prov = "pinnacle_ps3838+matchbook"
        elif has_ps:
            prov = "pinnacle_ps3838"
        else:
            prov = "matchbook"

        return OddsFetchReport(
            ok=True,
            provider_used=prov,
            status="ok",
            events=combined,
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


def _safe_decimal_odd(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val <= 1.0001 or val != val or val > 1000.0:
        return None
    return val


def parse_ps3838_compact_payload(
    sport: str,
    payload: Any,
) -> list[SharpEvent]:
    """Parse Pinnacle's official PS3838 /sports-service/sv/compact/events (btg=1, mk=3) payload.

    Strictly uses section 'n' (pre-match non-live) and ignores 'l' (in-play live).
    Per PS3838 frontend enum `et = {awayTeam: 0, homeTeam: 1, draw: 2}`:
      - ev[0] = event_id, ev[1] = home_team, ev[2] = away_team, ev[4] = start_time_ms
      - ev[8]['0'][2] = [away_decimal, home_decimal, draw_decimal_or_null, ...]
    """
    if not isinstance(payload, dict):
        return []
    non_live = payload.get("n")
    if not isinstance(non_live, list):
        return []

    out: list[SharpEvent] = []
    seen_ids: set[int] = set()

    for sport_entry in non_live:
        if not isinstance(sport_entry, list) or len(sport_entry) < 3:
            continue
        leagues = sport_entry[2]
        if not isinstance(leagues, list):
            continue
        for lg in leagues:
            if not isinstance(lg, list) or len(lg) < 3:
                continue
            league_name = str(lg[1] or sport.upper()).strip()
            evs = lg[2]
            if not isinstance(evs, list):
                continue
            for ev in evs:
                if not isinstance(ev, list) or len(ev) < 9:
                    continue
                try:
                    ev_id = int(ev[0])
                except (TypeError, ValueError):
                    continue
                if ev_id in seen_ids:
                    continue
                home_name = str(ev[1] or "").strip()
                away_name = str(ev[2] or "").strip()
                if not home_name or not away_name:
                    continue
                try:
                    start_ms = float(ev[4])
                    if start_ms < 1e11:
                        continue
                    start_dt = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc)
                except (TypeError, ValueError, OSError):
                    continue

                periods = ev[8]
                if not isinstance(periods, dict):
                    continue
                p0 = periods.get("0")
                if not isinstance(p0, list) or len(p0) < 3:
                    continue
                ml = p0[2]
                if not isinstance(ml, list) or len(ml) < 2:
                    continue

                # Verified against PS3838 JS enum et={awayTeam:0, homeTeam:1, draw:2}
                odd_away = _safe_decimal_odd(ml[0])
                odd_home = _safe_decimal_odd(ml[1])
                odd_draw = _safe_decimal_odd(ml[2]) if len(ml) >= 3 else None
                if odd_home is None or odd_away is None:
                    continue

                out.append(
                    SharpEvent(
                        event_id=f"ps3838:{ev_id}",
                        sport=sport,
                        league=league_name,
                        home_team=home_name,
                        away_team=away_name,
                        start_time_utc=start_dt,
                        bookmaker="pinnacle_ps3838",
                        odds_home=odd_home,
                        odds_away=odd_away,
                        odds_draw=odd_draw,
                        is_three_way=(odd_draw is not None),
                    )
                )
                seen_ids.add(ev_id)

    return out


def parse_matchbook_payload(
    sport: str,
    payload: Any,
    *,
    min_avail_eur: float = 5.0,
    max_prob_spread: float = 0.06,
) -> list[SharpEvent]:
    """Parse Matchbook Exchange /edge/rest/events into liquid pre-match SharpEvent objects.

    Requires strict two-sided orderbook liquidity (both back and lay >= min_avail_eur,
    implied prob spread <= max_prob_spread) so thin/stale exchange quotes are never used.
    Uses best back odds (overround >= 1.00, cleanly handled by devig_power).
    """
    raw_events = payload.get("events") if isinstance(payload, dict) else payload
    if not isinstance(raw_events, list):
        return []

    target_mkt_type = "one_x_two" if sport == "soccer" else "money_line"
    out: list[SharpEvent] = []
    seen_ids: set[str] = set()

    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        if ev.get("status") != "open" or ev.get("in-running-flag") is True:
            continue
        ev_id = str(ev.get("id") or "").strip()
        if not ev_id or ev_id in seen_ids:
            continue
        start_dt = _parse_iso_utc(ev.get("start"))
        if start_dt is None:
            continue

        ev_name = str(ev.get("name") or "").strip()
        league_name = sport.upper()
        for tag in ev.get("meta-tags") or []:
            if isinstance(tag, dict) and str(tag.get("type") or "").upper() == "COMPETITION":
                cname = str(tag.get("name") or "").strip()
                if cname:
                    league_name = cname
                    break

        markets = ev.get("markets") or []
        mkt = next(
            (
                m
                for m in markets
                if isinstance(m, dict)
                and m.get("market-type") == target_mkt_type
                and m.get("status") == "open"
            ),
            None,
        )
        if mkt is None:
            continue

        open_runners = [
            r
            for r in (mkt.get("runners") or [])
            if isinstance(r, dict) and r.get("status") == "open"
        ]
        expected_runners = 3 if target_mkt_type == "one_x_two" else 2
        if len(open_runners) != expected_runners:
            continue

        parsed_runners: list[tuple[str, float, float]] = []
        valid_book = True
        for ru in open_runners:
            rname = str(ru.get("name") or "").strip()
            if not rname:
                valid_book = False
                break
            backs: list[float] = []
            lays: list[float] = []
            for pr in ru.get("prices") or []:
                if not isinstance(pr, dict):
                    continue
                side = str(pr.get("side") or "").lower()
                avail = float(pr.get("available-amount") or 0.0)
                if avail < min_avail_eur:
                    continue
                dec = _safe_decimal_odd(pr.get("decimal-odds") or pr.get("odds"))
                if dec is None:
                    continue
                if side == "back":
                    backs.append(dec)
                elif side == "lay":
                    lays.append(dec)
            if not backs or not lays:
                valid_book = False
                break
            best_back = max(backs)
            best_lay = min(lays)
            if best_lay < best_back - 1e-6:
                valid_book = False
                break
            prob_spread = (1.0 / best_back) - (1.0 / best_lay)
            if prob_spread > max_prob_spread + 1e-9:
                valid_book = False
                break
            parsed_runners.append((rname, best_back, best_lay))

        if not valid_book or len(parsed_runners) != expected_runners:
            continue

        odd_draw: float | None = None
        lay_draw: float | None = None
        team_runners: list[tuple[str, float, float]] = []
        for rname, rback, rlay in parsed_runners:
            if target_mkt_type == "one_x_two" and rname.lower() in ("draw", "tie"):
                odd_draw = rback
                lay_draw = rlay
            else:
                team_runners.append((rname, rback, rlay))

        if len(team_runners) != 2:
            continue
        if target_mkt_type == "one_x_two" and odd_draw is None:
            continue

        # US naming "Away at Home" -> runner 1 is Home, runner 0 is Away
        if " at " in ev_name.lower():
            away_name, odd_away, lay_away = team_runners[0]
            home_name, odd_home, lay_home = team_runners[1]
        else:
            home_name, odd_home, lay_home = team_runners[0]
            away_name, odd_away, lay_away = team_runners[1]

        out.append(
            SharpEvent(
                event_id=f"mb:{ev_id}",
                sport=sport,
                league=league_name,
                home_team=home_name,
                away_team=away_name,
                start_time_utc=start_dt,
                bookmaker="matchbook",
                odds_home=odd_home,
                odds_away=odd_away,
                odds_draw=odd_draw,
                is_three_way=(odd_draw is not None),
                lay_odds_home=lay_home,
                lay_odds_away=lay_away,
                lay_odds_draw=lay_draw,
            )
        )
        seen_ids.add(ev_id)

    return out


def deduplicate_sharp_events(
    primary: list[SharpEvent],
    secondary: list[SharpEvent],
    *,
    time_tolerance_hours: float = 6.0,
) -> list[SharpEvent]:
    """Merge primary (Pinnacle/PS3838) and secondary (Matchbook) events without duplicates.

    Prevents duplicate SharpEvent entries for the same match (which would otherwise cause
    SKIP_MATCH_AMBIGUOUS in match_poly_event_to_sharp). Primary always wins on overlap.
    """
    merged: list[SharpEvent] = []

    def _is_dup(cand: SharpEvent, existing: list[SharpEvent]) -> bool:
        for ex in existing:
            if ex.sport != cand.sport or ex.is_three_way != cand.is_three_way:
                continue
            diff_h = abs((ex.start_time_utc - cand.start_time_utc).total_seconds()) / 3600.0
            if diff_h > time_tolerance_hours + 1e-9:
                continue
            direct = (
                entities_match(cand.home_team, ex.home_team, sport=cand.sport)
                and entities_match(cand.away_team, ex.away_team, sport=cand.sport)
            )
            swapped = (
                entities_match(cand.home_team, ex.away_team, sport=cand.sport)
                and entities_match(cand.away_team, ex.home_team, sport=cand.sport)
            )
            if direct or swapped:
                return True
        return False

    for ev in primary:
        if not _is_dup(ev, merged):
            merged.append(ev)
    for ev in secondary:
        if not _is_dup(ev, merged):
            merged.append(ev)
    return merged
