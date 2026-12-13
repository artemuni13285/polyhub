from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import httpx

from .config import BotConfig
from .stations import Station

logger = logging.getLogger(__name__)

IEM_DAILY_JSON_URL = "https://mesonet.agron.iastate.edu/api/1/daily.json"
OPEN_METEO_HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"


def f_to_c(temp_f: float) -> float:
    return (temp_f - 32.0) * 5.0 / 9.0


@dataclass(slots=True)
class StationBiasStats:
    icao: str
    city: str
    unit: str
    bias: float  # actual_daily_max - historical_forecast_daily_max (in station unit)
    rmse: float | None  # unbiased residual RMSE after applying bias (in station unit)
    raw_rmse: float | None
    samples: int
    calibrated: bool
    source: str
    updated_at: str


def compute_bias_and_rmse(
    observed_by_day: Mapping[str, float],
    forecast_by_day: Mapping[str, float],
    unit: str,
    min_samples: int = 7,
    fallback_bias_c: float = 0.5,
    fallback_bias_f: float = 0.9,
) -> tuple[float, float | None, float | None, int, bool]:
    """Calculate station-level forecast bias (fact - forecast) and residual RMSE.

    Clamps extreme outliers safely to avoid sensor corruption.
    Returns (bias, residual_rmse, raw_rmse, samples, is_calibrated).
    """
    is_f = unit.strip().upper() == "F"
    diffs: list[float] = []
    for day_str, obs_val in observed_by_day.items():
        fc_val = forecast_by_day.get(day_str)
        if fc_val is None or obs_val is None:
            continue
        if math.isnan(obs_val) or math.isnan(fc_val):
            continue
        diffs.append(float(obs_val) - float(fc_val))

    if len(diffs) < min_samples:
        fb = fallback_bias_f if is_f else fallback_bias_c
        return fb, None, None, len(diffs), False

    raw_bias = sum(diffs) / len(diffs)
    max_neg, max_pos = (-6.3, 7.2) if is_f else (-3.5, 4.0)
    bias = max(max_neg, min(max_pos, raw_bias))

    raw_rmse = math.sqrt(sum(d * d for d in diffs) / len(diffs))
    residual_rmse = math.sqrt(sum((d - bias) ** 2 for d in diffs) / len(diffs))
    max_rmse = 7.2 if is_f else 4.0
    residual_rmse = min(residual_rmse, max_rmse)
    raw_rmse = min(raw_rmse, max_rmse)

    return round(bias, 3), round(residual_rmse, 3), round(raw_rmse, 3), len(diffs), True


class StationBiasCalibrator:
    """Computes and caches 24h station-specific bias & RMSE in data/station_bias.json."""

    def __init__(self, cfg: BotConfig, cache_path: str | Path | None = None) -> None:
        self.cfg = cfg
        self.cache_path = Path(cache_path or cfg.station_bias_path)
        self._stats: dict[str, StationBiasStats] = {}
        self._last_refresh_utc: datetime | None = None

    def load_cache(self) -> int:
        """Load cached station bias stats from disk if present."""
        if not self.cache_path.exists():
            return 0
        try:
            payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
            updated_str = payload.get("updated_at")
            if updated_str:
                self._last_refresh_utc = datetime.fromisoformat(updated_str)
            stations_raw = payload.get("stations") or {}
            loaded: dict[str, StationBiasStats] = {}
            for icao, item in stations_raw.items():
                loaded[icao.upper()] = StationBiasStats(
                    icao=str(item["icao"]).upper(),
                    city=str(item.get("city", "")),
                    unit=str(item.get("unit", "C")).upper(),
                    bias=float(item["bias"]),
                    rmse=(float(item["rmse"]) if item.get("rmse") is not None else None),
                    raw_rmse=(float(item["raw_rmse"]) if item.get("raw_rmse") is not None else None),
                    samples=int(item.get("samples", 0)),
                    calibrated=bool(item.get("calibrated", False)),
                    source=str(item.get("source", "cache")),
                    updated_at=str(item.get("updated_at", "")),
                )
            self._stats = loaded
            return len(loaded)
        except Exception as exc:
            logger.warning("Не удалось прочитать кэш калибровки %s: %s", self.cache_path, exc)
            return 0

    def save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = {
            "updated_at": now_iso,
            "lookback_days": self.cfg.calibration_lookback_days,
            "calibrated_count": sum(1 for s in self._stats.values() if s.calibrated),
            "total_count": len(self._stats),
            "stations": {icao: asdict(st) for icao, st in sorted(self._stats.items())},
        }
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.cache_path)

    def is_stale(self, stations: Sequence[Station]) -> bool:
        if not self._stats or self._last_refresh_utc is None:
            return True
        age = (datetime.now(timezone.utc) - self._last_refresh_utc).total_seconds()
        if age >= self.cfg.calibration_ttl_seconds:
            return True
        # Also refresh if active stations are missing from cache
        for st in stations:
            if st.icao.upper() not in self._stats:
                return True
        return False

    def get_station_stats(self, station: Station) -> StationBiasStats:
        found = self._stats.get(station.icao.upper())
        if found is not None:
            return found
        return StationBiasStats(
            icao=station.icao.upper(),
            city=station.city,
            unit=station.unit,
            bias=self.cfg.fallback_bias_for_unit(station.unit),
            rmse=None,
            raw_rmse=None,
            samples=0,
            calibrated=False,
            source="fallback_default",
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def calibrated_count(self, icaos: Sequence[str] | None = None) -> tuple[int, int]:
        if icaos is None:
            vals = list(self._stats.values())
        else:
            vals = [self._stats[c.upper()] for c in icaos if c.upper() in self._stats]
        return sum(1 for v in vals if v.calibrated), len(vals)

    async def refresh_if_needed(
        self,
        stations: Sequence[Station],
        force: bool = False,
        save_to_disk: bool = True,
    ) -> dict[str, StationBiasStats]:
        if not self._stats:
            self.load_cache()
        if not force and not self.is_stale(stations):
            return dict(self._stats)

        unique_stations = list({s.icao.upper(): s for s in stations}.values())
        if not unique_stations:
            return dict(self._stats)

        end_date = datetime.now(timezone.utc).date() - timedelta(days=1)
        start_date = end_date - timedelta(days=max(7, self.cfg.calibration_lookback_days) - 1)

        iem_sem = asyncio.Semaphore(4)
        om_sem = asyncio.Semaphore(2)

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.cfg.http_timeout_seconds, connect=10.0),
            headers={"User-Agent": "PolyWeatherSim/2.0", "Accept": "application/json"},
            follow_redirects=True,
        ) as client:

            async def _calibrate_one(st: Station) -> StationBiasStats:
                obs_map = await self._fetch_iem_observed_highs(client, st, start_date, end_date, iem_sem)
                fc_map: dict[str, float] = {}
                if len(obs_map) >= self.cfg.calibration_min_samples:
                    fc_map = await self._fetch_open_meteo_hist_highs(client, st, start_date, end_date, om_sem)

                bias, rmse, raw_rmse, n_samples, is_cal = compute_bias_and_rmse(
                    observed_by_day=obs_map,
                    forecast_by_day=fc_map,
                    unit=st.unit,
                    min_samples=self.cfg.calibration_min_samples,
                    fallback_bias_c=self.cfg.fallback_bias_c,
                    fallback_bias_f=self.cfg.fallback_bias_f,
                )
                return StationBiasStats(
                    icao=st.icao.upper(),
                    city=st.city,
                    unit=st.unit,
                    bias=bias,
                    rmse=rmse,
                    raw_rmse=raw_rmse,
                    samples=n_samples,
                    calibrated=is_cal,
                    source="iem+openmeteo_hist" if is_cal else "fallback_default",
                    updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )

            results = await asyncio.gather(*(_calibrate_one(st) for st in unique_stations))

        for res in results:
            self._stats[res.icao] = res
        self._last_refresh_utc = datetime.now(timezone.utc)

        cal_ok = sum(1 for r in results if r.calibrated)
        logger.info(
            "Калибровка станций завершена (%s..%s): откалибровано %d/%d, fallback=%d",
            start_date.isoformat(),
            end_date.isoformat(),
            cal_ok,
            len(results),
            len(results) - cal_ok,
        )
        if save_to_disk:
            self.save_cache()
        return dict(self._stats)

    async def _fetch_iem_observed_highs(
        self,
        client: httpx.AsyncClient,
        station: Station,
        start_date: date,
        end_date: date,
        sem: asyncio.Semaphore,
    ) -> dict[str, float]:
        if not station.iem_station or not station.iem_network:
            return {}

        # Collect distinct (year, month) pairs spanned by [start_date, end_date]
        ym_pairs: list[tuple[int, int]] = []
        cur = date(start_date.year, start_date.month, 1)
        end_ym = (end_date.year, end_date.month)
        while (cur.year, cur.month) <= end_ym:
            ym_pairs.append((cur.year, cur.month))
            if cur.month == 12:
                cur = date(cur.year + 1, 1, 1)
            else:
                cur = date(cur.year, cur.month + 1, 1)

        obs: dict[str, float] = {}
        start_iso = start_date.isoformat()
        end_iso = end_date.isoformat()

        for yr, mo in ym_pairs:
            params = {
                "station": station.iem_station,
                "network": station.iem_network,
                "year": yr,
                "month": mo,
            }
            try:
                async with sem:
                    resp = await client.get(IEM_DAILY_JSON_URL, params=params)
                if resp.status_code != 200:
                    continue
                data = resp.json().get("data", [])
                for row in data:
                    d_str = str(row.get("date") or "")[:10]
                    if not (start_iso <= d_str <= end_iso):
                        continue
                    max_f = row.get("max_tmpf")
                    if max_f is None:
                        continue
                    val_f = float(max_f)
                    obs[d_str] = val_f if station.unit == "F" else f_to_c(val_f)
            except Exception as exc:
                logger.debug("IEM error for %s (%d-%02d): %s", station.icao, yr, mo, exc)
        return obs

    async def _fetch_open_meteo_hist_highs(
        self,
        client: httpx.AsyncClient,
        station: Station,
        start_date: date,
        end_date: date,
        sem: asyncio.Semaphore,
    ) -> dict[str, float]:
        temp_unit = "fahrenheit" if station.unit == "F" else "celsius"
        params = {
            "latitude": station.lat,
            "longitude": station.lon,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "daily": "temperature_2m_max",
            "models": ",".join(self.cfg.ensemble_models),
            "temperature_unit": temp_unit,
            "timezone": station.timezone,
        }
        for attempt in range(3):
            try:
                async with sem:
                    resp = await client.get(OPEN_METEO_HISTORICAL_FORECAST_URL, params=params)
                if resp.status_code == 429:
                    retry_after = float(resp.headers.get("Retry-After", 8.0 * (attempt + 1)))
                    await asyncio.sleep(min(retry_after + 1.0, 65.0))
                    continue
                if resp.status_code != 200:
                    return {}
                daily = resp.json().get("daily") or {}
                times = daily.get("time") or []
                model_series = [
                    vals
                    for k, vals in daily.items()
                    if k != "time" and k.startswith("temperature_2m_max") and isinstance(vals, list)
                ]
                if not times or not model_series:
                    return {}
                out: dict[str, float] = {}
                for i, d_str in enumerate(times):
                    vals_i = [float(s[i]) for s in model_series if i < len(s) and s[i] is not None]
                    if vals_i:
                        out[str(d_str)[:10]] = sum(vals_i) / len(vals_i)
                return out
            except Exception as exc:
                if attempt < 2:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                logger.debug("Open-Meteo hist error for %s: %s", station.icao, exc)
        return {}
