from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import httpx

from .stations import Station

logger = logging.getLogger(__name__)

OPEN_METEO_ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
AVIATIONWEATHER_METAR_URL = "https://aviationweather.gov/api/data/metar"
NWS_POINTS_URL = "https://api.weather.gov/points"

_T_GROUP_RE = re.compile(r"\bT([01])(\d{3})\d{4}\b")


class WeatherAPIError(RuntimeError):
    """Raised when Open-Meteo or AviationWeather API returns a critical failure."""


@dataclass(slots=True)
class MetarDaySummary:
    icao: str
    target_date: date
    observed_max_c: float
    observed_max_f: float
    current_temp_c: float
    current_temp_f: float
    obs_count: int
    latest_obs_local: datetime

    def max_in_unit(self, unit: str) -> float:
        return self.observed_max_f if unit.upper() == "F" else self.observed_max_c

    def current_in_unit(self, unit: str) -> float:
        return self.current_temp_f if unit.upper() == "F" else self.current_temp_c

    def is_fresh(self, now_local: datetime, max_age_seconds: int = 7200) -> bool:
        age = (now_local - self.latest_obs_local).total_seconds()
        return -600.0 <= age <= float(max_age_seconds)


def c_to_f(temp_c: float) -> float:
    return temp_c * 9.0 / 5.0 + 32.0


def is_speci_metar(record: Mapping[str, Any]) -> bool:
    """Polymarket resolves strictly on routine METAR reports; SPECI observations do not count."""
    mtype = str(record.get("metarType") or "").strip().upper()
    if mtype == "SPECI":
        return True
    raw_ob = str(record.get("rawOb") or "").lstrip().upper()
    if raw_ob.startswith("SPECI"):
        return True
    return False


def parse_metar_temp_c(record: Mapping[str, Any]) -> float | None:
    """Extract routine METAR temperature in Celsius (preferring T-group tenths remark)."""
    if is_speci_metar(record):
        return None

    raw_ob = str(record.get("rawOb") or "")
    m = _T_GROUP_RE.search(raw_ob)
    if m:
        sign = -1.0 if m.group(1) == "1" else 1.0
        return sign * (int(m.group(2)) / 10.0)

    temp_val = record.get("temp")
    if temp_val is not None:
        try:
            return float(temp_val)
        except (TypeError, ValueError):
            return None
    return None


def parse_metar_obs_utc(record: Mapping[str, Any]) -> datetime | None:
    """Parse METAR observation timestamp into timezone-aware UTC datetime."""
    obs_time = record.get("obsTime")
    if obs_time is not None:
        try:
            return datetime.fromtimestamp(float(obs_time), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            pass

    report_time = record.get("reportTime")
    if isinstance(report_time, str) and report_time.strip():
        try:
            iso = report_time.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def summarize_metar_for_station(
    records: Iterable[Mapping[str, Any]],
    station: Station,
    target_date: date,
) -> MetarDaySummary | None:
    """Compute observed routine METAR daily high and latest temp for station's local date."""
    temps_c: list[float] = []
    latest_local: datetime | None = None
    latest_temp_c: float | None = None
    tz = station.tz
    icao_up = station.icao.upper()

    for rec in records:
        if str(rec.get("icaoId") or "").strip().upper() != icao_up:
            continue
        temp_c = parse_metar_temp_c(rec)
        if temp_c is None:
            continue
        obs_utc = parse_metar_obs_utc(rec)
        if obs_utc is None:
            continue
        obs_local = obs_utc.astimezone(tz)
        if obs_local.date() != target_date:
            continue
        temps_c.append(temp_c)
        if latest_local is None or obs_local > latest_local:
            latest_local = obs_local
            latest_temp_c = temp_c

    if not temps_c or latest_local is None or latest_temp_c is None:
        return None

    max_c = max(temps_c)
    return MetarDaySummary(
        icao=icao_up,
        target_date=target_date,
        observed_max_c=max_c,
        observed_max_f=c_to_f(max_c),
        current_temp_c=latest_temp_c,
        current_temp_f=c_to_f(latest_temp_c),
        obs_count=len(temps_c),
        latest_obs_local=latest_local,
    )


class WeatherAPIClient:
    """Async client for Open-Meteo Ensemble, Regional High-Res, NWS, and AviationWeather METAR.

    Supports an atomic shared disk cache (`cache_dir`) so `sim_poly_weather` and `live_poly_weather`
    share 3-hour Open-Meteo forecasts without duplicating quota consumption or hitting HTTP 429.
    """

    def __init__(
        self,
        timeout: float = 25.0,
        max_retries: int = 3,
        forecast_cache_ttl_seconds: int = 10800,
        open_meteo_concurrency: int = 1,
        cache_dir: str | Path | None = None,
        open_meteo_pacing_seconds: float = 0.35,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._cache_ttl = forecast_cache_ttl_seconds
        self._stale_fallback_ttl = max(forecast_cache_ttl_seconds * 4, 43200)
        self._om_sem = asyncio.Semaphore(max(1, open_meteo_concurrency))
        self._nws_sem = asyncio.Semaphore(4)
        self._om_pacing = max(0.0, float(open_meteo_pacing_seconds))
        self._last_om_call_mono: float = 0.0
        self._cache_dir: Path | None = Path(cache_dir) if cache_dir else None
        if self._cache_dir is not None:
            try:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("Не удалось создать директорию кэша %s: %s", self._cache_dir, exc)
                self._cache_dir = None
        self._client: httpx.AsyncClient | None = None
        self._forecast_cache: dict[tuple[str, str, tuple[str, ...]], tuple[float, dict[str, Any]]] = {}
        self._highres_cache: dict[tuple[str, str, tuple[str, ...]], tuple[float, dict[str, dict[str, float]]]] = {}
        self._nws_url_cache: dict[str, str] = {}
        self._nws_forecast_cache: dict[str, tuple[float, dict[str, float]]] = {}

    def _disk_cache_path(self, namespace: str, key_str: str) -> Path | None:
        if self._cache_dir is None:
            return None
        digest = hashlib.sha256(f"{namespace}:{key_str}".encode("utf-8")).hexdigest()[:20]
        safe_ns = re.sub(r"[^a-zA-Z0-9_-]", "_", namespace)
        return self._cache_dir / f"{safe_ns}_{digest}.json"

    def _read_disk_cache(self, namespace: str, key_str: str, *, max_age_sec: float) -> Any | None:
        p = self._disk_cache_path(namespace, key_str)
        if p is None or not p.exists():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            ts = float(raw.get("fetched_at_epoch", 0.0))
            age = time.time() - ts
            if 0.0 <= age < max_age_sec:
                return raw.get("payload")
        except Exception:
            return None
        return None

    def _write_disk_cache(self, namespace: str, key_str: str, payload: Any) -> None:
        p = self._disk_cache_path(namespace, key_str)
        if p is None:
            return
        tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}.{random.randint(10000, 99999)}")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps({"fetched_at_epoch": time.time(), "key": key_str, "payload": payload})
            tmp.write_text(data, encoding="utf-8")
            os.replace(tmp, p)
        except OSError as exc:
            logger.debug("Ошибка записи дискового кэша %s: %s", p, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    async def _pace_open_meteo(self) -> None:
        if self._om_pacing <= 0.0:
            return
        now = time.monotonic()
        wait = self._om_pacing - (now - self._last_om_call_mono)
        if wait > 0.0:
            await asyncio.sleep(wait)
        self._last_om_call_mono = time.monotonic()

    async def __aenter__(self) -> WeatherAPIClient:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                headers={
                    "User-Agent": "PolyWeatherSim/2.0 (weather-paper-bot)",
                    "Accept": "application/json",
                },
                limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("WeatherAPIClient is not started. Call start() first.")
        return self._client

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        allow_204: bool = False,
    ) -> Any:
        last_err: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self.client.get(url, params=params)
                if resp.status_code == 204 and allow_204:
                    return []
                if resp.status_code == 429:
                    base_backoff = 6.0 * (2 ** attempt)
                    try:
                        retry_after = float(resp.headers.get("Retry-After", base_backoff))
                    except (TypeError, ValueError):
                        retry_after = base_backoff
                    if attempt < self._max_retries:
                        jitter = random.uniform(0.5, 2.5)
                        wait_sec = min(max(retry_after, base_backoff) + jitter, 90.0)
                        logger.warning("HTTP 429 от %s — ждём %.1fs перед повтором (%d/%d)", url, wait_sec, attempt + 1, self._max_retries)
                        await asyncio.sleep(wait_sec)
                        continue
                    raise WeatherAPIError(f"HTTP 429 rate-limited on {url}")
                if resp.status_code >= 500:
                    if attempt < self._max_retries:
                        await asyncio.sleep(1.0 * (attempt + 1))
                        continue
                    raise WeatherAPIError(f"HTTP {resp.status_code} on {url}: {resp.text[:200]}")
                if resp.status_code >= 400:
                    raise WeatherAPIError(f"HTTP {resp.status_code} on {url}: {resp.text[:300]}")
                return resp.json()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise WeatherAPIError(f"Network error calling {url}: {exc}") from exc
            except ValueError as exc:
                raise WeatherAPIError(f"Invalid JSON from {url}: {exc}") from exc
        raise WeatherAPIError(f"Failed calling {url}: {last_err}")

    async def get_ensemble_forecast(
        self,
        station: Station,
        models: Sequence[str],
        forecast_days: int = 3,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetch hourly temperature_2m ensemble members from Open-Meteo with memory + atomic shared disk TTL cache."""
        models_tuple = tuple(models)
        cache_key = (station.icao.upper(), station.unit.upper(), models_tuple)
        disk_key = f"{station.icao.upper()}:{station.unit.upper()}:{','.join(models_tuple)}:d{forecast_days}"
        now_mono = time.monotonic()

        if not force_refresh and cache_key in self._forecast_cache:
            ts_cached, cached_payload = self._forecast_cache[cache_key]
            if now_mono - ts_cached < self._cache_ttl:
                return cached_payload

        if not force_refresh:
            disk_hit = self._read_disk_cache("ensemble", disk_key, max_age_sec=self._cache_ttl)
            if isinstance(disk_hit, dict) and "hourly" in disk_hit:
                self._forecast_cache[cache_key] = (now_mono, disk_hit)
                return disk_hit

        temp_unit = "fahrenheit" if station.unit.upper() == "F" else "celsius"
        params = {
            "latitude": station.lat,
            "longitude": station.lon,
            "hourly": "temperature_2m",
            "models": ",".join(models_tuple),
            "temperature_unit": temp_unit,
            "timezone": station.timezone,
            "forecast_days": forecast_days,
        }

        try:
            async with self._om_sem:
                # Re-check shared disk cache after acquiring semaphore in case sibling process just populated it
                if not force_refresh:
                    disk_hit2 = self._read_disk_cache("ensemble", disk_key, max_age_sec=self._cache_ttl)
                    if isinstance(disk_hit2, dict) and "hourly" in disk_hit2:
                        self._forecast_cache[cache_key] = (time.monotonic(), disk_hit2)
                        return disk_hit2
                await self._pace_open_meteo()
                payload = await self._get_json(OPEN_METEO_ENSEMBLE_URL, params=params)
        except WeatherAPIError as exc:
            stale_hit = self._read_disk_cache("ensemble", disk_key, max_age_sec=self._stale_fallback_ttl)
            if isinstance(stale_hit, dict) and "hourly" in stale_hit:
                logger.warning(
                    "Open-Meteo fallback на кэш для %s (%s): %s",
                    station.icao,
                    disk_key,
                    exc,
                )
                self._forecast_cache[cache_key] = (time.monotonic(), stale_hit)
                return stale_hit
            raise

        if not isinstance(payload, dict) or "hourly" not in payload:
            raise WeatherAPIError(f"Unexpected Open-Meteo response for {station.icao}: {str(payload)[:200]}")

        self._forecast_cache[cache_key] = (time.monotonic(), payload)
        self._write_disk_cache("ensemble", disk_key, payload)
        return payload

    async def get_regional_highres_hourly(
        self,
        station: Station,
        forecast_days: int = 3,
        force_refresh: bool = False,
    ) -> dict[str, dict[str, float]]:
        """Fetch local high-resolution models (US HRRR/NBM + NWS; EU ICON-D2/UKMO-2km/AROME/ICON-EU).

        Returns mapping: `{model_name: {local_iso_hour_str ("YYYY-MM-DDTHH:MM"): temp_in_station_unit}}`.
        Gracefully returns {} on any regional outage without failing the scan.
        """
        combined: dict[str, dict[str, float]] = {}

        if station.highres_models:
            om_hr = await self._get_open_meteo_highres(station, forecast_days=forecast_days, force_refresh=force_refresh)
            combined.update(om_hr)

        if station.use_nws and station.unit.upper() == "F":
            nws_curve = await self._get_nws_hourly(station, force_refresh=force_refresh)
            if nws_curve:
                combined["nws_hourly"] = nws_curve

        return combined

    async def _get_open_meteo_highres(
        self,
        station: Station,
        forecast_days: int = 3,
        force_refresh: bool = False,
    ) -> dict[str, dict[str, float]]:
        models_tuple = tuple(station.highres_models)
        if not models_tuple:
            return {}
        cache_key = (station.icao.upper(), station.unit.upper(), models_tuple)
        disk_key = f"{station.icao.upper()}:{station.unit.upper()}:{','.join(models_tuple)}:d{forecast_days}"
        now_mono = time.monotonic()

        if not force_refresh and cache_key in self._highres_cache:
            ts_cached, cached = self._highres_cache[cache_key]
            if now_mono - ts_cached < self._cache_ttl:
                return cached

        if not force_refresh:
            disk_hit = self._read_disk_cache("highres", disk_key, max_age_sec=self._cache_ttl)
            if isinstance(disk_hit, dict):
                self._highres_cache[cache_key] = (now_mono, disk_hit)
                return disk_hit

        temp_unit = "fahrenheit" if station.unit.upper() == "F" else "celsius"
        params = {
            "latitude": station.lat,
            "longitude": station.lon,
            "hourly": "temperature_2m",
            "models": ",".join(models_tuple),
            "temperature_unit": temp_unit,
            "timezone": station.timezone,
            "forecast_days": forecast_days,
        }
        try:
            async with self._om_sem:
                if not force_refresh:
                    disk_hit2 = self._read_disk_cache("highres", disk_key, max_age_sec=self._cache_ttl)
                    if isinstance(disk_hit2, dict):
                        self._highres_cache[cache_key] = (time.monotonic(), disk_hit2)
                        return disk_hit2
                await self._pace_open_meteo()
                payload = await self._get_json(OPEN_METEO_FORECAST_URL, params=params)
        except WeatherAPIError as exc:
            stale_hit = self._read_disk_cache("highres", disk_key, max_age_sec=self._stale_fallback_ttl)
            if isinstance(stale_hit, dict):
                self._highres_cache[cache_key] = (time.monotonic(), stale_hit)
                return stale_hit
            logger.debug("High-res Open-Meteo недоступен для %s: %s", station.icao, exc)
            return {}

        hourly = payload.get("hourly") if isinstance(payload, dict) else None
        if not isinstance(hourly, dict):
            return {}
        times = hourly.get("time") or []
        result: dict[str, dict[str, float]] = {}
        for k, vals in hourly.items():
            if k == "time" or not k.startswith("temperature_2m") or not isinstance(vals, list):
                continue
            model_name = k.replace("temperature_2m_", "", 1) if k != "temperature_2m" else models_tuple[0]
            curve: dict[str, float] = {}
            for ts, v in zip(times, vals):
                if v is not None and isinstance(ts, str):
                    curve[ts[:16]] = float(v)
            if curve:
                result[model_name] = curve

        self._highres_cache[cache_key] = (time.monotonic(), result)
        self._write_disk_cache("highres", disk_key, result)
        return result

    async def _get_nws_hourly(
        self,
        station: Station,
        force_refresh: bool = False,
    ) -> dict[str, float]:
        icao = station.icao.upper()
        now_mono = time.monotonic()
        if not force_refresh and icao in self._nws_forecast_cache:
            ts_cached, cached = self._nws_forecast_cache[icao]
            if now_mono - ts_cached < self._cache_ttl:
                return cached

        try:
            fc_url = self._nws_url_cache.get(icao)
            if not fc_url:
                async with self._nws_sem:
                    pt = await self._get_json(f"{NWS_POINTS_URL}/{station.lat:.4f},{station.lon:.4f}")
                fc_url = str((pt.get("properties") or {}).get("forecastHourly") or "")
                if not fc_url:
                    return {}
                self._nws_url_cache[icao] = fc_url

            async with self._nws_sem:
                fc = await self._get_json(fc_url)
            periods = (fc.get("properties") or {}).get("periods") or []
            curve: dict[str, float] = {}
            tz = station.tz
            for per in periods:
                start_s = per.get("startTime")
                temp_v = per.get("temperature")
                temp_u = str(per.get("temperatureUnit") or "F").upper()
                if not start_s or temp_v is None:
                    continue
                dt = datetime.fromisoformat(str(start_s)).astimezone(tz)
                val_f = float(temp_v) if temp_u == "F" else c_to_f(float(temp_v))
                curve[dt.strftime("%Y-%m-%dT%H:%M")] = val_f
            if curve:
                self._nws_forecast_cache[icao] = (time.monotonic(), curve)
            return curve
        except Exception as exc:
            logger.debug("NWS hourly недоступен для %s: %s", icao, exc)
            return {}

    async def get_metar_batch(
        self,
        icaos: Sequence[str],
        hours: int = 30,
    ) -> list[dict[str, Any]]:
        """Fetch routine METAR observations in small safe chunks from AviationWeather.

        AviationWeather /api/data/metar silently truncates responses at 400 total records
        per HTTP request. chunk_size=4 keeps responses <= ~250 records, with automatic
        1-by-1 split fallback if any chunk returns >=380 records.
        """
        unique_icaos = sorted({c.strip().upper() for c in icaos if c and c.strip()})
        if not unique_icaos:
            return []

        sem = asyncio.Semaphore(4)
        chunk_size = 4

        async def _fetch_chunk(chunk: list[str]) -> list[dict[str, Any]]:
            params = {
                "ids": ",".join(chunk),
                "format": "json",
                "hours": int(hours),
            }
            async with sem:
                data = await self._get_json(AVIATIONWEATHER_METAR_URL, params=params, allow_204=True)
            records = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

            if len(records) >= 380 and len(chunk) > 1:
                logger.warning(
                    "METAR batch %s вернул %d записей (близко к лимиту 400) — дозапрашиваем поштучно",
                    chunk,
                    len(records),
                )
                split_records: list[dict[str, Any]] = []
                for single in chunk:
                    split_records.extend(await _fetch_chunk([single]))
                return split_records
            return records

        chunks = [unique_icaos[i : i + chunk_size] for i in range(0, len(unique_icaos), chunk_size)]
        results = await asyncio.gather(*(_fetch_chunk(ch) for ch in chunks))
        all_records: list[dict[str, Any]] = []
        for batch in results:
            all_records.extend(batch)
        return all_records
