from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

import httpx

from .pricing_engine import IVSurface, OptionQuote

logger = logging.getLogger(__name__)

DERIBIT_PUBLIC_BASE = "https://www.deribit.com/api/v2/public"
BINANCE_TICKER_URL = "https://api.binance.com/api/v3/ticker/price"
BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"

DERIBIT_INDEX_NAMES: dict[str, str] = {
    "BTC": "btc_usd",
    "ETH": "eth_usd",
    "SOL": "sol_usd",
}

DERIBIT_PERP_INSTRUMENTS: dict[str, str] = {
    "BTC": "BTC-PERPETUAL",
    "ETH": "ETH-PERPETUAL",
    "SOL": "SOL_USDC-PERPETUAL",
}

BINANCE_SYMBOLS: dict[str, str] = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
}

_MONTHS: dict[str, int] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

# Matches BTC-18DEC26-50000-C, ETH-26MAR27-4600-P, SOL_USDC-25DEC26-96-P, SOL_USDC-18DEC26-57d5-C
_DERIBIT_OPT_RE = re.compile(
    r"^(BTC|ETH|SOL_USDC)-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:[dD.]\d+)?)-([CP])$"
)


class MarketDataError(RuntimeError):
    """Raised on critical network / API failures from Deribit or Binance."""


class DeribitMaintenanceError(MarketDataError):
    """Raised when Deribit explicitly reports scheduled system_maintenance (HTTP 503 / code 11051)."""


def is_deribit_maintenance_response(status_code: int, body_text: str) -> bool:
    """Detect Deribit JSON-RPC scheduled maintenance (HTTP 503 + system_maintenance / code 11051)."""
    if status_code not in (502, 503, 504):
        return False
    low = (body_text or "").lower()
    return "system_maintenance" in low or '"code":11051' in low.replace(" ", "")


@dataclass(slots=True)
class AssetMarketData:
    asset: str
    deribit_spot: float
    binance_spot: float | None
    divergence_pct: float | None
    feed_ok: bool
    feed_note: str
    surface: IVSurface
    options_count: int
    expiries_count: int
    atm_iv_7d: float | None
    rv_7d: float | None = None
    rv_source: str = ""


def compute_realized_volatility(
    closes: Sequence[float],
    *,
    bar_seconds: float = 3600.0,
    min_returns: int = 24,
) -> float | None:
    """Compute annualized log-return realized volatility from ordered bar closes."""
    if bar_seconds <= 0.0:
        return None
    clean: list[float] = []
    for raw in closes:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val) and val > 0.0:
            clean.append(val)
    if len(clean) < min_returns + 1:
        return None
    rets = [math.log(clean[i] / clean[i - 1]) for i in range(1, len(clean))]
    n = len(rets)
    if n < max(2, min_returns):
        return None
    mean_r = sum(rets) / n
    var = sum((r - mean_r) ** 2 for r in rets) / (n - 1)
    if not math.isfinite(var) or var <= 0.0:
        return None
    periods_per_year = (365.0 * 86400.0) / float(bar_seconds)
    rv = math.sqrt(var * periods_per_year)
    return rv if math.isfinite(rv) and rv > 0.0 else None


def parse_deribit_instrument_name(instrument_name: str) -> tuple[str, datetime, float, str] | None:
    """Parse Deribit option instrument name into (asset, expiry_utc_0800, strike, option_type)."""
    m = _DERIBIT_OPT_RE.match((instrument_name or "").strip().upper())
    if not m:
        return None
    raw_prefix, day_s, mon_s, yr_s, strike_s, opt_type = m.groups()
    asset = "SOL" if raw_prefix == "SOL_USDC" else raw_prefix
    mon = _MONTHS.get(mon_s)
    if mon is None:
        return None
    try:
        year = 2000 + int(yr_s)
        day = int(day_s)
        # Deribit options settle at 08:00 UTC on expiry date
        expiry_utc = datetime(year, mon, day, 8, 0, 0, tzinfo=timezone.utc)
        strike = float(strike_s.replace("D", ".").replace("d", "."))
    except ValueError:
        return None
    if strike <= 0.0:
        return None
    return asset, expiry_utc, strike, opt_type


def parse_deribit_book_summary(
    raw_items: list[dict[str, Any]],
    target_asset: str,
) -> list[OptionQuote]:
    """Convert raw Deribit get_book_summary_by_currency items into OptionQuote records."""
    wanted = target_asset.upper()
    quotes: list[OptionQuote] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        parsed = parse_deribit_instrument_name(str(item.get("instrument_name") or ""))
        if parsed is None:
            continue
        asset, expiry_utc, strike, opt_type = parsed
        if asset != wanted:
            continue
        raw_iv = item.get("mark_iv")
        raw_und = item.get("underlying_price")
        if raw_iv is None or raw_und is None:
            continue
        try:
            mark_iv_dec = float(raw_iv) / 100.0  # Deribit returns IV in percent (e.g. 61.73 -> 0.6173)
            underlying = float(raw_und)
            oi = float(item.get("open_interest") or 0.0)
            bid = float(item["bid_price"]) if item.get("bid_price") is not None else None
            ask = float(item["ask_price"]) if item.get("ask_price") is not None else None
        except (TypeError, ValueError):
            continue
        if mark_iv_dec <= 0.0 or underlying <= 0.0:
            continue
        quotes.append(
            OptionQuote(
                expiry_utc=expiry_utc,
                strike=strike,
                mark_iv=mark_iv_dec,
                underlying_price=underlying,
                option_type=opt_type,
                open_interest=oi,
                bid_price=bid,
                ask_price=ask,
            )
        )
    return quotes


class DeribitBinanceClient:
    """Async public client for Deribit options/index + Binance spot cross-check with TTL caching."""

    def __init__(
        self,
        *,
        timeout: float = 25.0,
        max_retries: int = 2,
        cache_ttl_seconds: float = 75.0,
        rv_cache_ttl_seconds: float = 900.0,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._cache_ttl = cache_ttl_seconds
        self._rv_cache_ttl = float(rv_cache_ttl_seconds)
        self._client: httpx.AsyncClient | None = None
        # currency -> (monotonic_ts, raw_list)
        self._board_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # asset -> (monotonic_ts, rv_7d, source)
        self._rv_cache: dict[str, tuple[float, float, str]] = {}

    async def __aenter__(self) -> DeribitBinanceClient:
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
            raise RuntimeError("DeribitBinanceClient is not started. Call start() first.")
        return self._client

    async def _get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        last_err: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self.client.get(url, params=params)
                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("Retry-After", 1.5 * (attempt + 1)))
                    if attempt < self._max_retries:
                        await asyncio.sleep(min(retry_after, 8.0))
                        continue
                    raise MarketDataError(f"HTTP 429 rate-limited on {url}")
                if resp.status_code >= 500:
                    if is_deribit_maintenance_response(resp.status_code, resp.text):
                        raise DeribitMaintenanceError(
                            f"Deribit system_maintenance (HTTP {resp.status_code}) on {url}: {resp.text[:200]}"
                        )
                    if attempt < self._max_retries:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue
                    raise MarketDataError(f"HTTP {resp.status_code} on {url}: {resp.text[:200]}")
                if resp.status_code >= 400:
                    raise MarketDataError(f"HTTP {resp.status_code} on {url}: {resp.text[:250]}")
                return resp.json()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue
                raise MarketDataError(f"Network error calling {url}: {exc}") from exc
            except ValueError as exc:
                raise MarketDataError(f"Invalid JSON from {url}: {exc}") from exc
        raise MarketDataError(f"Failed calling {url}: {last_err}")

    async def get_deribit_index_price(self, asset: str) -> float:
        idx_name = DERIBIT_INDEX_NAMES[asset.upper()]
        payload = await self._get_json(
            f"{DERIBIT_PUBLIC_BASE}/get_index_price",
            params={"index_name": idx_name},
        )
        res = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(res, dict) or res.get("index_price") is None:
            raise MarketDataError(f"Unexpected Deribit index payload for {idx_name}: {str(payload)[:200]}")
        price = float(res["index_price"])
        if price <= 0.0:
            raise MarketDataError(f"Non-positive Deribit index price for {idx_name}: {price}")
        return price

    async def get_deribit_options_board(
        self,
        currency: str,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        cur = currency.upper()
        now = time.monotonic()
        cached = self._board_cache.get(cur)
        if not force_refresh and cached is not None and (now - cached[0]) < self._cache_ttl:
            return cached[1]

        payload = await self._get_json(
            f"{DERIBIT_PUBLIC_BASE}/get_book_summary_by_currency",
            params={"currency": cur, "kind": "option"},
        )
        res = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(res, list):
            raise MarketDataError(f"Unexpected Deribit book summary payload for {cur}: {str(payload)[:200]}")
        items = [x for x in res if isinstance(x, dict)]
        self._board_cache[cur] = (now, items)
        return items

    async def get_binance_spot_price(self, asset: str) -> float | None:
        symbol = BINANCE_SYMBOLS.get(asset.upper())
        if not symbol:
            return None
        try:
            payload = await self._get_json(BINANCE_TICKER_URL, params={"symbol": symbol})
            if isinstance(payload, dict) and payload.get("price") is not None:
                px = float(payload["price"])
                return px if px > 0.0 else None
        except MarketDataError as exc:
            logger.warning("Binance spot fetch failed for %s: %s", symbol, exc)
        return None

    async def get_binance_rv_7d(self, asset: str) -> float | None:
        """Fetch last 7 days of closed 1h klines from Binance and compute annualized RV_7d."""
        symbol = BINANCE_SYMBOLS.get(asset.upper())
        if not symbol:
            return None
        try:
            payload = await self._get_json(
                BINANCE_KLINES_URL,
                params={"symbol": symbol, "interval": "1h", "limit": 170},
            )
            if not isinstance(payload, list) or len(payload) < 26:
                return None
            now_ms = int(time.time() * 1000)
            bars = payload
            # Drop the currently forming unclosed bar if its close_time is in the future
            if isinstance(bars[-1], (list, tuple)) and len(bars[-1]) > 6:
                try:
                    if int(bars[-1][6]) > now_ms:
                        bars = bars[:-1]
                except (TypeError, ValueError):
                    bars = bars[:-1]
            # Keep last 169 closed 1h bars = 168 hourly returns = 7.0 days
            bars = bars[-169:]
            closes = [
                float(row[4])
                for row in bars
                if isinstance(row, (list, tuple)) and len(row) > 4
            ]
            return compute_realized_volatility(closes, bar_seconds=3600.0, min_returns=72)
        except (MarketDataError, TypeError, ValueError) as exc:
            logger.warning("Binance 1h klines RV_7d fetch failed for %s: %s", symbol, exc)
            return None

    async def get_deribit_rv_7d(self, asset: str) -> float | None:
        """Fallback: fetch last 7 days of 1h perpetual closes from Deribit TradingView endpoint."""
        inst = DERIBIT_PERP_INSTRUMENTS.get(asset.upper())
        if not inst:
            return None
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - int(7.2 * 86400 * 1000)
        try:
            payload = await self._get_json(
                f"{DERIBIT_PUBLIC_BASE}/get_tradingview_chart_data",
                params={
                    "instrument_name": inst,
                    "resolution": "60",
                    "start_timestamp": start_ms,
                    "end_timestamp": end_ms,
                },
            )
            res = payload.get("result") if isinstance(payload, dict) else None
            raw_closes = res.get("close") if isinstance(res, dict) else None
            if not isinstance(raw_closes, list) or len(raw_closes) < 26:
                return None
            # Drop currently forming candle and keep last 169 closed 1h bars
            closed = raw_closes[:-1][-169:]
            return compute_realized_volatility(closed, bar_seconds=3600.0, min_returns=72)
        except (MarketDataError, TypeError, ValueError) as exc:
            logger.warning("Deribit 1h chart RV_7d fetch failed for %s: %s", inst, exc)
            return None

    async def get_realized_volatility_7d(
        self,
        asset: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[float | None, str]:
        """Return cached (rv_7d, source) from Binance 1h klines with Deribit 1h fallback.

        On complete feed failure returns (None, "fallback_iv_atm") so pricing falls back cleanly to IV_ATM.
        """
        sym = asset.upper()
        now = time.monotonic()
        cached = self._rv_cache.get(sym)
        if not force_refresh and cached is not None and (now - cached[0]) < self._rv_cache_ttl:
            return cached[1], cached[2]

        rv = await self.get_binance_rv_7d(sym)
        if rv is not None:
            self._rv_cache[sym] = (now, rv, "binance_1h")
            return rv, "binance_1h"

        rv = await self.get_deribit_rv_7d(sym)
        if rv is not None:
            self._rv_cache[sym] = (now, rv, "deribit_1h")
            return rv, "deribit_1h"

        return None, "fallback_iv_atm"

    async def fetch_asset_market_data(
        self,
        asset: str,
        *,
        max_feed_divergence_pct: float = 0.005,
        force_refresh: bool = False,
        now_utc: datetime | None = None,
    ) -> AssetMarketData:
        sym = asset.upper()
        deribit_currency = "USDC" if sym == "SOL" else sym
        ref = now_utc or datetime.now(timezone.utc)

        deribit_spot, raw_board, binance_spot, (rv_7d, rv_source) = await asyncio.gather(
            self.get_deribit_index_price(sym),
            self.get_deribit_options_board(deribit_currency, force_refresh=force_refresh),
            self.get_binance_spot_price(sym),
            self.get_realized_volatility_7d(sym, force_refresh=force_refresh),
        )

        quotes = parse_deribit_book_summary(raw_board, target_asset=sym)
        surface = IVSurface.from_quotes(
            asset=sym,
            spot_price=deribit_spot,
            quotes=quotes,
            now_utc=ref,
        )

        divergence_pct: float | None = None
        if binance_spot is None or binance_spot <= 0.0:
            feed_ok = False
            feed_note = "binance_spot_unavailable"
        else:
            divergence_pct = abs(deribit_spot - binance_spot) / binance_spot
            if divergence_pct > max_feed_divergence_pct:
                feed_ok = False
                feed_note = (
                    f"feed_divergence={divergence_pct*100:.3f}% > {max_feed_divergence_pct*100:.2f}% "
                    f"(deribit={deribit_spot:.2f}, binance={binance_spot:.2f})"
                )
            else:
                feed_ok = True
                feed_note = f"ok (div={divergence_pct*100:.3f}%)"

        return AssetMarketData(
            asset=sym,
            deribit_spot=deribit_spot,
            binance_spot=binance_spot,
            divergence_pct=divergence_pct,
            feed_ok=feed_ok,
            feed_note=feed_note,
            surface=surface,
            options_count=len(quotes),
            expiries_count=len(surface.slices),
            atm_iv_7d=surface.get_atm_iv(days=7.0),
            rv_7d=rv_7d,
            rv_source=rv_source,
        )
