from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.calibration import StationBiasCalibrator, StationBiasStats
from src.config import BotConfig, load_config
from src.db import WeatherDB
from src.orderbook import get_mid_price
from src.polymarket_api import (
    BucketMarket,
    PolymarketAPIError,
    PolymarketWeatherClient,
    TemperatureEvent,
    parse_market_resolution,
    parse_temperature_events,
)
from src.probability import (
    EnsembleDistribution,
    ProbabilityValidationError,
    compute_bucket_probabilities_from_weighted,
    extract_calibrated_daily_maxes,
    is_mean_inside_bucket,
    round_half_up,
)
from src.sizing import TradeEvaluation, compute_effective_equity, evaluate_side_entry
from src.stations import StationRegistry, get_synoptic_region
from src.telegram_bot import (
    TelegramWeatherBot,
    esc,
    format_position_win_potential_line,
    format_positions_portfolio_summary,
)
from src.weather_api import (
    MetarDaySummary,
    WeatherAPIClient,
    WeatherAPIError,
    summarize_metar_for_station,
)

# Ensure shared/clob_executor is importable both in Docker (/app/shared) and repo root
_HERE = Path(__file__).resolve().parent
for _cand in (_HERE, _HERE.parent):
    if (_cand / "shared").is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

try:
    from shared.clob_executor import (  # noqa: E402
        ClobExecutor,
        ClobExecutorConfig,
        load_live_credentials,
        load_wallet_guardrails,
        mask_proxy_url,
    )
except ImportError:
    ClobExecutor = None  # type: ignore[assignment,misc]
    ClobExecutorConfig = None  # type: ignore[assignment,misc]
    load_live_credentials = None  # type: ignore[assignment]
    load_wallet_guardrails = None  # type: ignore[assignment]

    def mask_proxy_url(raw: str | None) -> str:
        return "***" if raw else ""

logger = logging.getLogger("poly_weather")


@dataclass(slots=True)
class CandidateOpportunity:
    event: TemperatureEvent
    market: BucketMarket
    side: str  # "YES" | "NO"
    token_id: str
    distribution: EnsembleDistribution
    evaluation: TradeEvaluation
    has_fresh_metar: bool = False
    prefilter_blocked_reason: str | None = None


class PolyWeatherBot:
    """Paper-mode Polymarket temperature trading bot with station bias calibration, high-res blend, and 0d nowcast."""

    def __init__(
        self,
        cfg: BotConfig,
        stations: StationRegistry,
        executor: ClobExecutor | None = None,
    ) -> None:
        self.cfg = cfg
        self.stations = stations
        self.db = WeatherDB(cfg.db_path)
        self.calibrator = StationBiasCalibrator(cfg, cache_path=cfg.station_bias_path)
        if executor is not None:
            self.executor: ClobExecutor | None = executor
        elif cfg.execution_mode in ("LIVE_DRY_RUN", "MICRO_LIVE"):
            if ClobExecutor is None or ClobExecutorConfig is None or load_live_credentials is None:
                raise RuntimeError("shared.clob_executor is required for LIVE_DRY_RUN / MICRO_LIVE")
            creds = load_live_credentials()
            guardrails = load_wallet_guardrails() if load_wallet_guardrails is not None else None
            eff_proxy = cfg.proxy_url or creds.proxy_url
            if eff_proxy and not cfg.proxy_url:
                cfg.proxy_url = eff_proxy
            if cfg.sizing_mode == "percent":
                hard_cap = cfg.hard_max_order_usd
                max_order_pct = guardrails.max_trade_pct if guardrails is not None else (cfg.max_position_pct * 100.0)
            else:
                hard_cap = cfg.hard_max_order_usd if cfg.hard_max_order_usd is not None else cfg.max_order_usd
                max_order_pct = None
            self.executor = ClobExecutor(
                ClobExecutorConfig(
                    execution_mode=cfg.execution_mode,
                    proxy_url=eff_proxy,
                    require_proxy=True,
                    min_shares=max(5.0, cfg.min_order_shares),
                    min_order_usd=max(1.0, cfg.min_order_usd),
                    max_order_usd=hard_cap,
                    max_order_pct=max_order_pct,
                    min_order_max_equity_pct=cfg.min_order_max_equity_pct,
                    fee_rate_bps=int(round(cfg.taker_fee_rate * 10_000)),
                    max_consecutive_errors=cfg.kill_switch.max_consecutive_api_errors,
                ),
                credentials=creds,
            )
        else:
            self.executor = None

        self.poly = PolymarketWeatherClient(
            timeout=cfg.http_timeout_seconds,
            clob_concurrency=cfg.clob_concurrency,
            proxy_url=cfg.proxy_url or None,
        )
        self.weather = WeatherAPIClient(
            timeout=cfg.http_timeout_seconds,
            forecast_cache_ttl_seconds=cfg.forecast_cache_ttl_seconds,
            open_meteo_concurrency=cfg.open_meteo_concurrency,
            cache_dir=cfg.forecast_cache_dir or None,
        )
        self.tg = TelegramWeatherBot(cfg.telegram_bot_token, cfg.telegram_chat_id)

        self._trade_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._consecutive_weather_api_errors: int = 0
        self._consecutive_poly_api_errors: int = 0
        self._last_scan_utc: datetime | None = None
        self._last_events_count: int = 0
        self._last_cities_count: int = 0
        self._last_buckets_count: int = 0
        self._geoblock: dict[str, Any] = {"blocked": True, "ip": "unknown", "country": "unknown", "region": ""}

    @property
    def _consecutive_api_errors(self) -> int:
        return max(self._consecutive_weather_api_errors, self._consecutive_poly_api_errors)

    @_consecutive_api_errors.setter
    def _consecutive_api_errors(self, value: int) -> None:
        val = max(0, int(value))
        self._consecutive_weather_api_errors = val
        self._consecutive_poly_api_errors = val

    def _position_region(self, pos: dict[str, Any]) -> str:
        icao = str(pos.get("station_icao") or "")
        city = str(pos.get("city") or "")
        st = self.stations.get_by_icao(icao) if icao else None
        if st is None and city:
            st = self.stations.get_by_city(city)
        if st is not None:
            return st.synoptic_region
        return get_synoptic_region(city, icao)

    def _build_region_day_counts(self, open_positions: list[dict[str, Any]]) -> Counter[tuple[str, str]]:
        counts: Counter[tuple[str, str]] = Counter()
        for p in open_positions:
            reg = self._position_region(p)
            tdate = str(p.get("target_date") or "")
            if reg and tdate:
                counts[(reg, tdate)] += 1
        return counts

    @property
    def _execution_status_label(self) -> str:
        if self.cfg.execution_mode == "LIVE_DRY_RUN":
            return "dry_run"
        if self.cfg.execution_mode == "MICRO_LIVE":
            return "live"
        return "paper"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start_clients(self, connect_db: bool = True, start_tg: bool = True) -> None:
        self.calibrator.load_cache()
        if connect_db:
            await self.db.connect()
            await self.db.init_bot_state(self.cfg.bot_id, self.cfg.initial_balance_usd)
            last_scan_str = await self.db.get_meta(self.cfg.bot_id, "last_scan_at")
            if last_scan_str:
                try:
                    self._last_scan_utc = datetime.fromisoformat(last_scan_str)
                except ValueError:
                    pass
        await self.poly.start()
        await self.weather.start()
        if start_tg:
            await self.tg.start()
            self._register_telegram_commands()

    async def close_clients(self) -> None:
        await self.tg.close()
        await self.weather.close()
        await self.poly.close()
        await self.db.close()

    def _register_telegram_commands(self) -> None:
        self.tg.register_command("status", self._cmd_status)
        self.tg.register_command("positions", self._cmd_positions)
        self.tg.register_command("stats", self._cmd_stats)
        self.tg.register_command("scan", self._cmd_scan)
        self.tg.register_command("pause", self._cmd_pause)
        self.tg.register_command("resume", self._cmd_resume)
        self.tg.register_command("start", self._cmd_status)
        self.tg.register_command("help", self._cmd_help)

    # ------------------------------------------------------------------
    # Discovery & Valuation
    # ------------------------------------------------------------------
    async def discover_events(self) -> tuple[list[TemperatureEvent], list[str]]:
        raw_events = await self.poly.fetch_active_highest_temp_events()
        events, skipped = parse_temperature_events(
            raw_events=raw_events,
            station_registry=self.stations,
            horizons_days=self.cfg.horizons_days,
            now_utc=datetime.now(timezone.utc),
        )
        self._last_events_count = len(events)
        self._last_cities_count = len({e.city for e in events})
        self._last_buckets_count = sum(len(e.markets) for e in events)
        if skipped:
            unique_skipped = sorted(set(skipped))
            logger.info(
                "Пропущены рынки без верифицированной станции (%d): %s",
                len(unique_skipped),
                ", ".join(unique_skipped[:10]),
            )
        return events, skipped

    async def compute_portfolio_snapshot(self, fetch_mtm_mid: bool = True) -> dict[str, Any]:
        """Compute realized capital (Kill-Switch basis) and reference mid-price MTM.

        Hold-to-expiration accounting:
          - `realized_equity_usd = cash_usd + sum(open cost_usd)` == `initial_balance + realized_pnl`
          - Kill-Switch uses strictly `realized_equity_usd` (never tripped by temporary bid-ask spreads).
          - Reference MTM marks open shares at CLOB `mid = (best_bid + best_ask) / 2`.
        """
        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None:
            raise RuntimeError("Bot state missing")

        open_positions = await self.db.get_open_positions(self.cfg.bot_id)

        async def _mark_pos(pos: dict[str, Any]) -> tuple[dict[str, Any], float, float]:
            fallback = float(pos["entry_vwap"])
            if not fetch_mtm_mid:
                return pos, fallback, float(pos["cost_usd"])
            try:
                book = await self.poly.get_orderbook(str(pos["token_id"]))
                mid = get_mid_price(book, fallback_price=fallback)
            except Exception:
                mid = fallback
            return pos, mid, float(pos["shares"]) * mid

        marked = await asyncio.gather(*(_mark_pos(p) for p in open_positions)) if open_positions else []

        cash_usd = float(state["cash_usd"])
        positions_cost = sum(float(p["cost_usd"]) for p in open_positions)
        positions_mid_value = sum(m[2] for m in marked)

        realized_equity_usd = cash_usd + positions_cost
        mtm_mid_equity_usd = cash_usd + positions_mid_value
        effective_equity_usd = compute_effective_equity(
            cash_usd,
            positions_cost,
            positions_mid_value if fetch_mtm_mid else None,
        )
        unrealized_mid_pnl_usd = positions_mid_value - positions_cost
        unrealized_mid_pnl_pct = (unrealized_mid_pnl_usd / positions_cost * 100.0) if positions_cost > 0 else 0.0

        initial_bal = float(state["initial_balance_usd"])
        peak_equity = max(float(state["peak_equity_usd"]), realized_equity_usd)
        daily_start = float(state["daily_start_equity_usd"])

        if peak_equity > float(state["peak_equity_usd"]) + 1e-6:
            await self.db.update_equity_watermarks(self.cfg.bot_id, peak_equity_usd=peak_equity)

        daily_realized_pnl_usd = realized_equity_usd - daily_start
        daily_realized_pnl_pct = (daily_realized_pnl_usd / daily_start * 100.0) if daily_start > 0 else 0.0
        total_realized_pnl_usd = realized_equity_usd - initial_bal
        total_realized_pnl_pct = (total_realized_pnl_usd / initial_bal * 100.0) if initial_bal > 0 else 0.0
        realized_drawdown_pct = max(
            0.0,
            ((peak_equity - realized_equity_usd) / peak_equity * 100.0) if peak_equity > 0 else 0.0,
        )
        mtm_drawdown_pct = max(
            0.0,
            ((peak_equity - mtm_mid_equity_usd) / peak_equity * 100.0) if peak_equity > 0 else 0.0,
        )

        return {
            "state": state,
            "marked_positions": marked,
            "cash_usd": cash_usd,
            "positions_count": len(open_positions),
            "positions_cost": positions_cost,
            "positions_mid_value": positions_mid_value,
            "realized_equity_usd": realized_equity_usd,
            "mtm_mid_equity_usd": mtm_mid_equity_usd,
            "effective_equity_usd": effective_equity_usd,
            "unrealized_mid_pnl_usd": unrealized_mid_pnl_usd,
            "unrealized_mid_pnl_pct": unrealized_mid_pnl_pct,
            "peak_equity_usd": peak_equity,
            "daily_start_equity_usd": daily_start,
            "daily_realized_pnl_usd": daily_realized_pnl_usd,
            "daily_realized_pnl_pct": daily_realized_pnl_pct,
            "total_realized_pnl_usd": total_realized_pnl_usd,
            "total_realized_pnl_pct": total_realized_pnl_pct,
            "realized_drawdown_pct": realized_drawdown_pct,
            "mtm_drawdown_pct": mtm_drawdown_pct,
        }

    # ------------------------------------------------------------------
    # Core Scanning Engine (used by live loop, /scan, and --dry-run)
    # ------------------------------------------------------------------
    async def scan_opportunities(
        self,
        *,
        current_equity_usd: float,
        cash_usd: float,
        total_exposure_usd: float,
        event_exposure_map: dict[str, float],
        open_token_ids: set[str],
        open_condition_ids: set[str],
        open_event_slugs: set[str],
        city_exposure_map: dict[str, float] | None = None,
        open_region_day_counts: dict[tuple[str, str], int] | None = None,
        force_forecast_refresh: bool = False,
        save_calibration_cache: bool = True,
    ) -> tuple[list[TemperatureEvent], list[CandidateOpportunity], dict[str, Any]]:
        """Scan active temperature markets (0d-2d), calibrate bias/nowcast, and evaluate CLOB books."""
        events, skipped_stations = await self.discover_events()
        if not events:
            return [], [], {
                "skipped_stations": skipped_stations,
                "forecasts_ok": 0,
                "forecasts_err": 0,
                "books_fetched": 0,
                "max_prob_sum_err": 0.0,
                "calibrated_stations": 0,
                "total_active_stations": 0,
                "highres_stations": 0,
                "nowcast_events": 0,
            }

        unique_stations = {e.station.icao: e.station for e in events}

        # 0. Ensure 24h station bias & RMSE calibration is up to date
        await self.calibrator.refresh_if_needed(
            list(unique_stations.values()),
            force=False,
            save_to_disk=save_calibration_cache,
        )
        cal_ok, cal_total = self.calibrator.calibrated_count(list(unique_stations.keys()))

        # 1. Fetch live METAR batch for all unique stations with horizon == 0d
        icaos_0d = sorted({e.station.icao for e in events if e.horizon_days == 0})
        metar_records: list[dict[str, Any]] = []
        if icaos_0d:
            try:
                metar_records = await self.weather.get_metar_batch(icaos_0d, hours=self.cfg.metar_hours)
            except WeatherAPIError as exc:
                logger.warning("Ошибка загрузки METAR (продолжаем по ансамблям): %s", exc)

        # 2. Fetch Open-Meteo global ensembles + US/EU high-res models once per unique station
        forecasts: dict[str, dict[str, Any]] = {}
        highres_forecasts: dict[str, dict[str, dict[str, float]]] = {}
        forecasts_err = 0

        async def _fetch_station_weather(icao: str) -> None:
            nonlocal forecasts_err
            st = unique_stations[icao]
            try:
                forecasts[icao] = await self.weather.get_ensemble_forecast(
                    station=st,
                    models=self.cfg.ensemble_models,
                    forecast_days=3,
                    force_refresh=force_forecast_refresh,
                )
            except WeatherAPIError as exc:
                forecasts_err += 1
                logger.warning("Ошибка Open-Meteo для %s (%s): %s", st.city, icao, exc)
                return

            if st.highres_models or st.use_nws:
                hr = await self.weather.get_regional_highres_hourly(
                    station=st,
                    forecast_days=3,
                    force_refresh=force_forecast_refresh,
                )
                if hr:
                    highres_forecasts[icao] = hr

        await asyncio.gather(*(_fetch_station_weather(icao) for icao in unique_stations))

        if unique_stations and not forecasts:
            raise WeatherAPIError("All Open-Meteo ensemble requests failed during scan")

        # 3. Compute calibrated ensemble distributions per event & select candidate books
        now_utc = datetime.now(timezone.utc)
        book_targets: list[
            tuple[TemperatureEvent, BucketMarket, str, str, float, EnsembleDistribution, bool, str | None]
        ] = []
        max_prob_sum_err = 0.0
        nowcast_events = 0

        for ev in events:
            payload = forecasts.get(ev.station.icao)
            if payload is None:
                continue

            now_local = now_utc.astimezone(ev.station.tz)
            bias_stats: StationBiasStats = self.calibrator.get_station_stats(ev.station)
            sigma_model = self.cfg.sigma_model_for_horizon(
                horizon_days=ev.horizon_days,
                unit=ev.station.unit,
                station_rmse=bias_stats.rmse,
            )

            metar_summary: MetarDaySummary | None = None
            observed_max_unit: float | None = None
            current_metar_unit: float | None = None
            latest_metar_local: datetime | None = None
            has_fresh_metar = False

            if ev.horizon_days == 0 and metar_records:
                metar_summary = summarize_metar_for_station(metar_records, ev.station, ev.target_date)
                if metar_summary is not None:
                    observed_max_unit = metar_summary.max_in_unit(ev.station.unit)
                    if metar_summary.is_fresh(now_local, self.cfg.metar_fresh_max_age_seconds):
                        has_fresh_metar = True
                        current_metar_unit = metar_summary.current_in_unit(ev.station.unit)
                        latest_metar_local = metar_summary.latest_obs_local

            weighted_maxes, rem_mean, nowcast_delta, global_used, hr_used = extract_calibrated_daily_maxes(
                open_meteo_payload=payload,
                target_date=ev.target_date,
                horizon_days=ev.horizon_days,
                station_bias=bias_stats.bias,
                highres_hourly=highres_forecasts.get(ev.station.icao),
                highres_blend_weight=self.cfg.highres_blend_weight,
                now_local=now_local,
                observed_max_today=observed_max_unit,
                current_metar_temp=current_metar_unit,
                latest_metar_local=latest_metar_local,
                nowcast_delta_bounds=self.cfg.nowcast_bounds_for_unit(ev.station.unit),
                nowcast_near_weight=self.cfg.nowcast_near_weight,
                nowcast_far_weight=self.cfg.nowcast_far_weight,
                nowcast_near_hours=self.cfg.nowcast_near_hours,
                nowcast_min_local_hour=self.cfg.nowcast_min_local_hour,
            )
            if not weighted_maxes:
                logger.warning("Нет ансамблевых данных для %s %s", ev.city, ev.target_date)
                continue
            if nowcast_delta is not None:
                nowcast_events += 1

            try:
                sigma_tight_floor = self.cfg.sigma_tight_floor_for_horizon(
                    horizon_days=ev.horizon_days,
                    unit=ev.station.unit,
                )
                dist = compute_bucket_probabilities_from_weighted(
                    buckets=[bm.bucket for bm in ev.markets],
                    weighted_members=weighted_maxes,
                    sigma_model=sigma_model,
                    prob_sum_tolerance=self.cfg.prob_sum_tolerance,
                    models_used=global_used,
                    highres_models_used=hr_used,
                    station_bias_applied=bias_stats.bias,
                    nowcast_delta=nowcast_delta,
                    observed_max_today=observed_max_unit,
                    remaining_ensemble_mean=rem_mean,
                    station_rmse=bias_stats.rmse,
                    sigma_tight_floor=sigma_tight_floor,
                )
            except ProbabilityValidationError as exc:
                logger.warning("Ошибка валидации вероятностей %s %s: %s", ev.city, ev.target_date, exc)
                continue

            max_prob_sum_err = max(max_prob_sum_err, abs(sum(dist.bucket_probs.values()) - 1.0))

            # Event-level entry guards
            region_day_counts = open_region_day_counts or {}
            region_day_key = (ev.station.synoptic_region, ev.target_date.isoformat())
            event_block_reason: str | None = None
            if ev.hours_to_day_end < self.cfg.min_hours_to_day_end:
                event_block_reason = f"less_than_{self.cfg.min_hours_to_day_end:.1f}h_remaining ({ev.hours_to_day_end:.2f}h)"
            elif ev.event_slug in open_event_slugs and self.cfg.max_positions_per_event <= 1:
                event_block_reason = "event_position_limit_1"
            elif (
                self.cfg.max_positions_per_region_day > 0
                and region_day_counts.get(region_day_key, 0) >= self.cfg.max_positions_per_region_day
            ):
                event_block_reason = (
                    f"region_day_cap ({ev.station.synoptic_region} {ev.target_date.isoformat()} "
                    f">= {self.cfg.max_positions_per_region_day})"
                )
            elif ev.horizon_days == 0 and observed_max_unit is not None:
                max_yes_p = max((bm.gamma_yes_price or 0.0) for bm in ev.markets)
                if max_yes_p > self.cfg.metar_decided_price_threshold and (
                    dist.remaining_ensemble_mean is None or dist.remaining_ensemble_mean <= observed_max_unit
                ):
                    event_block_reason = (
                        f"metar_already_decided (obs={observed_max_unit:.1f}°{ev.station.unit}, "
                        f"lead_price={max_yes_p:.2f})"
                    )

            obs_int = round_half_up(observed_max_unit) if observed_max_unit is not None else None
            min_viable_prob = self.cfg.min_vwap_price * (1.0 + self.cfg.taker_fee_rate)

            for bm in ev.markets:
                p_yes = dist.bucket_probs[bm.bucket.label]
                p_no = dist.bucket_probs_no.get(bm.bucket.label, max(0.0, 1.0 - p_yes))

                for side, token_id, p_side, gamma_p in (
                    ("YES", bm.yes_token_id, p_yes, bm.gamma_yes_price),
                    ("NO", bm.no_token_id, p_no, bm.gamma_no_price),
                ):
                    if p_side < min_viable_prob:
                        continue
                    if gamma_p is not None:
                        if gamma_p > 0.92:
                            continue
                        if (p_side - gamma_p) < -0.06:
                            continue

                    block_reason = event_block_reason
                    if block_reason is None:
                        if token_id in open_token_ids:
                            block_reason = "duplicate_open_token"
                        elif bm.condition_id in open_condition_ids:
                            block_reason = "already_open_on_bucket"
                        elif side == "NO" and is_mean_inside_bucket(dist.ensemble_mean, bm.bucket):
                            block_reason = (
                                f"no_against_model_center (ens_mean={dist.ensemble_mean:.2f} inside {bm.bucket.label})"
                            )
                        elif (
                            side == "YES"
                            and obs_int is not None
                            and bm.bucket.max_int is not None
                            and obs_int > bm.bucket.max_int
                        ):
                            block_reason = f"metar_exceeded_bucket (obs_int={obs_int} > {bm.bucket.max_int})"

                    book_targets.append((ev, bm, side, token_id, p_side, dist, has_fresh_metar, block_reason))

        # 4. Fetch live CLOB orderbooks concurrently for prefiltered candidates
        unique_tids = sorted({t[3] for t in book_targets})
        books: dict[str, dict[str, Any] | None] = {}

        async def _fetch_book(tid: str) -> None:
            try:
                books[tid] = await self.poly.get_orderbook(tid)
            except PolymarketAPIError as exc:
                logger.warning("Ошибка CLOB /book для token %s: %s", tid[:16], exc)
                books[tid] = None

        if unique_tids:
            await asyncio.gather(*(_fetch_book(tid) for tid in unique_tids))

        # 5. Evaluate every candidate against live book spread, 2¢ depth, and suspect-edge ceiling
        city_exp_lookup = city_exposure_map or {}
        opportunities: list[CandidateOpportunity] = []
        for ev, bm, side, token_id, p_side, dist, has_fresh_metar, block_reason in book_targets:
            book = books.get(token_id)
            ev_exp = event_exposure_map.get(ev.event_slug, 0.0)
            c_exp = city_exp_lookup.get(ev.city.strip().lower(), 0.0)
            evaluation = evaluate_side_entry(
                book=book,
                p_side=p_side,
                current_equity_usd=current_equity_usd,
                cash_usd=cash_usd,
                current_event_exposure_usd=ev_exp,
                current_total_exposure_usd=total_exposure_usd,
                cfg=self.cfg,
                horizon_days=ev.horizon_days,
                has_fresh_metar=has_fresh_metar,
                current_city_exposure_usd=c_exp,
                side=side,
            )
            if block_reason is not None and evaluation.eligible:
                evaluation = TradeEvaluation(
                    eligible=False,
                    action="SKIP_FILTER",
                    reason=block_reason,
                    p_side=evaluation.p_side,
                    vwap=evaluation.vwap,
                    effective_price=evaluation.effective_price,
                    net_edge=evaluation.net_edge,
                    spread=evaluation.spread,
                    depth_within_2c_usd=evaluation.depth_within_2c_usd,
                    size_usd=evaluation.size_usd,
                    shares=0.0,
                    fee_usd=0.0,
                    available_usd=evaluation.available_usd,
                )

            opportunities.append(
                CandidateOpportunity(
                    event=ev,
                    market=bm,
                    side=side,
                    token_id=token_id,
                    distribution=dist,
                    evaluation=evaluation,
                    has_fresh_metar=has_fresh_metar,
                    prefilter_blocked_reason=block_reason,
                )
            )

        # Rank eligible trades first by net_edge descending, then non-eligible by net_edge
        opportunities.sort(
            key=lambda c: (
                1 if c.evaluation.eligible else 0,
                c.evaluation.net_edge if c.evaluation.net_edge is not None else -999.0,
            ),
            reverse=True,
        )

        meta = {
            "skipped_stations": skipped_stations,
            "forecasts_ok": len(forecasts),
            "forecasts_err": forecasts_err,
            "books_fetched": len(unique_tids),
            "max_prob_sum_err": max_prob_sum_err,
            "calibrated_stations": cal_ok,
            "total_active_stations": cal_total,
            "highres_stations": len(highres_forecasts),
            "nowcast_events": nowcast_events,
        }
        return events, opportunities, meta

    # ------------------------------------------------------------------
    # Live Trade Execution Cycle (every 15 minutes)
    # ------------------------------------------------------------------
    async def run_scan_and_trade_once(self) -> None:
        try:
            async with self._trade_lock:
                snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
                state = snap["state"]
                open_positions = [m[0] for m in snap["marked_positions"]]
                open_token_ids = {str(p["token_id"]) for p in open_positions}
                open_condition_ids = {str(p["condition_id"]) for p in open_positions}
                open_event_slugs = {str(p["event_slug"]) for p in open_positions}
                open_region_day_counts = self._build_region_day_counts(open_positions)
                total_exp, event_exp = await self.db.get_exposure_summary(self.cfg.bot_id)
                city_exp = await self.db.get_city_exposure_summary(self.cfg.bot_id)
                is_active = bool(state["is_active"])
                cash_usd = float(snap["cash_usd"])
                effective_equity_usd = float(snap["effective_equity_usd"])

            events, opportunities, meta = await self.scan_opportunities(
                current_equity_usd=effective_equity_usd,
                cash_usd=cash_usd,
                total_exposure_usd=total_exp,
                event_exposure_map=event_exp,
                open_token_ids=open_token_ids,
                open_condition_ids=open_condition_ids,
                open_event_slugs=open_event_slugs,
                city_exposure_map=city_exp,
                open_region_day_counts=dict(open_region_day_counts),
                force_forecast_refresh=False,
                save_calibration_cache=True,
            )

            self._consecutive_poly_api_errors = 0
            if meta["forecasts_ok"] > 0 or len(events) == 0:
                self._consecutive_weather_api_errors = 0
            self._last_scan_utc = datetime.now(timezone.utc)
            await self.db.set_meta(self.cfg.bot_id, "last_scan_at", self._last_scan_utc.isoformat(timespec="seconds"))

            action_counts = Counter(c.evaluation.action for c in opportunities)
            logger.info(
                "Скан завершён: событий=%d, городов=%d, калибр=%d/%d, highres=%d, nowcast=%d, "
                "стаканов=%d, eff_eq=$%.2f, max_sum_err=%.2e | сигналы: %s",
                len(events),
                self._last_cities_count,
                meta["calibrated_stations"],
                meta["total_active_stations"],
                meta["highres_stations"],
                meta["nowcast_events"],
                meta["books_fetched"],
                effective_equity_usd,
                meta["max_prob_sum_err"],
                dict(action_counts),
            )

            if not is_active:
                logger.info("Бот на паузе (%s) — торговые входы пропущены", state.get("pause_reason"))
                return

            bought_count = 0
            bought_sides = Counter()
            skipped_logged = 0

            async with self._trade_lock:
                snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
                state = snap["state"]
                if not state["is_active"]:
                    return
                cash_usd = float(snap["cash_usd"])
                effective_equity_usd = float(snap["effective_equity_usd"])
                mtm_drawdown_pct = float(snap["mtm_drawdown_pct"])
                mtm_stop_limit_pct = float(self.cfg.mtm_drawdown_stop_pct) * 100.0
                if mtm_stop_limit_pct > 0.0 and mtm_drawdown_pct >= mtm_stop_limit_pct - 1e-9:
                    logger.warning(
                        "SOFT MTM STOP: плавающая просадка %.2f%% >= %.1f%% "
                        "(mtm=$%.2f, peak=$%.2f, eff_eq=$%.2f) — новые входы временно заблокированы",
                        mtm_drawdown_pct,
                        mtm_stop_limit_pct,
                        snap["mtm_mid_equity_usd"],
                        snap["peak_equity_usd"],
                        effective_equity_usd,
                    )
                    return

                total_exp, event_exp = await self.db.get_exposure_summary(self.cfg.bot_id)
                city_exp = await self.db.get_city_exposure_summary(self.cfg.bot_id)
                open_positions = [m[0] for m in snap["marked_positions"]]
                open_token_ids = {str(p["token_id"]) for p in open_positions}
                open_condition_ids = {str(p["condition_id"]) for p in open_positions}
                open_event_slugs = {str(p["event_slug"]) for p in open_positions}
                open_region_day_counts = self._build_region_day_counts(open_positions)

                for cand in opportunities:
                    ev = cand.event
                    bm = cand.market
                    dist = cand.distribution
                    eval_res = cand.evaluation

                    if not eval_res.eligible:
                        should_log = (
                            eval_res.action in ("SKIP_SPREAD", "SKIP_SUSPECT_EDGE")
                            and (eval_res.net_edge or -1.0) >= self.cfg.min_net_edge
                        ) or (
                            eval_res.action in ("SKIP_LIQUIDITY", "SKIP_FILTER")
                            and (eval_res.net_edge or -1.0) >= self.cfg.min_net_edge
                        ) or (
                            eval_res.action == "SKIP_EDGE"
                            and eval_res.net_edge is not None
                            and eval_res.net_edge >= self.cfg.skip_edge_log_threshold
                        )
                        if should_log and skipped_logged < 30:
                            await self.db.log_skip(
                                bot_id=self.cfg.bot_id,
                                action=eval_res.action,
                                city=ev.city,
                                target_date=ev.target_date.isoformat(),
                                horizon_days=ev.horizon_days,
                                bucket_label=bm.bucket.label,
                                side=cand.side,
                                token_id=cand.token_id,
                                model_prob=eval_res.p_side,
                                market_vwap=eval_res.vwap,
                                net_edge=eval_res.net_edge,
                                ensemble_mean=dist.ensemble_mean,
                                ensemble_std=dist.sigma_eff,
                                size_usd=eval_res.size_usd,
                                note=eval_res.reason,
                            )
                            skipped_logged += 1
                        continue

                    # Pacing limit: max N new trades per 15-minute scan cycle
                    if bought_count >= self.cfg.max_new_trades_per_cycle:
                        if skipped_logged < 35:
                            await self.db.log_skip(
                                bot_id=self.cfg.bot_id,
                                action="SKIP_FILTER",
                                city=ev.city,
                                target_date=ev.target_date.isoformat(),
                                horizon_days=ev.horizon_days,
                                bucket_label=bm.bucket.label,
                                side=cand.side,
                                token_id=cand.token_id,
                                model_prob=eval_res.p_side,
                                market_vwap=eval_res.vwap,
                                net_edge=eval_res.net_edge,
                                ensemble_mean=dist.ensemble_mean,
                                ensemble_std=dist.sigma_eff,
                                size_usd=eval_res.size_usd,
                                note=f"cycle_trade_cap ({self.cfg.max_new_trades_per_cycle}/cycle)",
                            )
                            skipped_logged += 1
                        continue

                    # Strict 1 open position per event (city + date), 1 per synoptic region-day, & no duplicate token/condition
                    if (
                        cand.token_id in open_token_ids
                        or bm.condition_id in open_condition_ids
                        or (self.cfg.max_positions_per_event <= 1 and ev.event_slug in open_event_slugs)
                    ):
                        continue

                    if cand.side == "NO" and is_mean_inside_bucket(dist.ensemble_mean, bm.bucket):
                        continue

                    region_day_key = (ev.station.synoptic_region, ev.target_date.isoformat())
                    if (
                        self.cfg.max_positions_per_region_day > 0
                        and open_region_day_counts[region_day_key] >= self.cfg.max_positions_per_region_day
                    ):
                        if skipped_logged < 35:
                            await self.db.log_skip(
                                bot_id=self.cfg.bot_id,
                                action="SKIP_FILTER",
                                city=ev.city,
                                target_date=ev.target_date.isoformat(),
                                horizon_days=ev.horizon_days,
                                bucket_label=bm.bucket.label,
                                side=cand.side,
                                token_id=cand.token_id,
                                model_prob=eval_res.p_side,
                                market_vwap=eval_res.vwap,
                                net_edge=eval_res.net_edge,
                                ensemble_mean=dist.ensemble_mean,
                                ensemble_std=dist.sigma_eff,
                                size_usd=eval_res.size_usd,
                                note=(
                                    f"region_day_cap ({ev.station.synoptic_region} "
                                    f"{ev.target_date.isoformat()} >= {self.cfg.max_positions_per_region_day})"
                                ),
                            )
                            skipped_logged += 1
                        continue

                    cur_ev_exp = event_exp.get(ev.event_slug, 0.0)
                    city_key = ev.city.strip().lower()
                    cur_city_exp = city_exp.get(city_key, 0.0)
                    fresh_book = await self.poly.get_orderbook(cand.token_id)
                    final_eval = evaluate_side_entry(
                        book=fresh_book,
                        p_side=eval_res.p_side,
                        current_equity_usd=effective_equity_usd,
                        cash_usd=cash_usd,
                        current_event_exposure_usd=cur_ev_exp,
                        current_total_exposure_usd=total_exp,
                        cfg=self.cfg,
                        horizon_days=ev.horizon_days,
                        has_fresh_metar=cand.has_fresh_metar,
                        current_city_exposure_usd=cur_city_exp,
                        side=cand.side,
                    )
                    if (
                        not final_eval.eligible
                        or final_eval.vwap is None
                        or final_eval.effective_price is None
                        or final_eval.net_edge is None
                    ):
                        if skipped_logged < 35:
                            await self.db.log_skip(
                                bot_id=self.cfg.bot_id,
                                action=final_eval.action,
                                city=ev.city,
                                target_date=ev.target_date.isoformat(),
                                horizon_days=ev.horizon_days,
                                bucket_label=bm.bucket.label,
                                side=cand.side,
                                token_id=cand.token_id,
                                model_prob=final_eval.p_side,
                                market_vwap=final_eval.vwap,
                                net_edge=final_eval.net_edge,
                                ensemble_mean=dist.ensemble_mean,
                                ensemble_std=dist.sigma_eff,
                                size_usd=final_eval.size_usd,
                                note=f"recheck:{final_eval.reason}",
                            )
                            skipped_logged += 1
                        continue

                    stake_pct = (final_eval.size_usd / effective_equity_usd * 100.0) if effective_equity_usd > 0 else 0.0
                    note_parts = [
                        f"eff_eq=${effective_equity_usd:.2f}",
                        f"size_pct={stake_pct:.2f}%",
                        f"reg={ev.station.synoptic_region}",
                        f"bias={dist.station_bias_applied:+.2f}",
                        f"sig_eff={dist.sigma_eff:.2f}",
                        f"sig_no={dist.sigma_for_no:.2f}",
                        f"spr={final_eval.spread:.3f}" if final_eval.spread is not None else "spr=-",
                        f"d2c=${final_eval.depth_within_2c_usd:.0f}",
                    ]
                    if dist.highres_models_used:
                        note_parts.append(f"hr={','.join(dist.highres_models_used)}")
                    if dist.nowcast_delta is not None:
                        note_parts.append(f"nc={dist.nowcast_delta:+.2f}")
                    if dist.observed_max_today is not None:
                        note_parts.append(f"metar={dist.observed_max_today:.1f}")

                    exec_shares = final_eval.shares
                    exec_vwap = final_eval.vwap
                    exec_eff_price = final_eval.effective_price
                    exec_cost_usd = final_eval.size_usd
                    exec_fee_usd = final_eval.fee_usd

                    if self.executor is not None:
                        if self.cfg.sizing_mode == "percent" and load_wallet_guardrails is not None:
                            refreshed = load_wallet_guardrails()
                            self.executor.cfg.max_order_pct = refreshed.max_trade_pct
                        order_res = await self.executor.place_order(
                            token_id=cand.token_id,
                            side="BUY",
                            price=final_eval.vwap,
                            size_usd=final_eval.size_usd,
                            order_type=self.cfg.live_order_type,
                            market_label=f"{ev.city} {ev.target_date} {bm.bucket.label} {cand.side}",
                            effective_equity_usd=effective_equity_usd,
                        )
                        if order_res.kill_switch_triggered:
                            await self.db.set_bot_active(
                                self.cfg.bot_id,
                                False,
                                f"KILL-SWITCH: {order_res.kill_switch_reason}",
                            )
                            logger.error("KILL-SWITCH triggered by CLOB executor: %s", order_res.kill_switch_reason)
                            break
                        if not order_res.ok:
                            if skipped_logged < 35:
                                await self.db.log_skip(
                                    bot_id=self.cfg.bot_id,
                                    action=order_res.reason or "SKIP_LIVE_REJECTED",
                                    city=ev.city,
                                    target_date=ev.target_date.isoformat(),
                                    horizon_days=ev.horizon_days,
                                    bucket_label=bm.bucket.label,
                                    side=cand.side,
                                    token_id=cand.token_id,
                                    model_prob=final_eval.p_side,
                                    market_vwap=final_eval.vwap,
                                    net_edge=final_eval.net_edge,
                                    ensemble_mean=dist.ensemble_mean,
                                    ensemble_std=dist.sigma_eff,
                                    size_usd=final_eval.size_usd,
                                    note=f"clob_{order_res.reason}: {order_res.error}",
                                )
                                skipped_logged += 1
                            continue
                        if not order_res.dry_run and order_res.shares > 0:
                            exec_shares = order_res.shares
                            exec_vwap = order_res.fill_price
                            exec_cost_usd = order_res.filled_usd
                            exec_fee_usd = order_res.fee_usd
                            exec_eff_price = min(0.999, exec_vwap * (1.0 + self.cfg.taker_fee_rate))
                        note_parts.insert(
                            0,
                            f"exec={self._execution_status_label};oid={order_res.order_id};signed={int(order_res.signed)}",
                        )

                    pos_id, cash_after = await self.db.open_position_and_log_buy(
                        bot_id=self.cfg.bot_id,
                        event_slug=ev.event_slug,
                        condition_id=bm.condition_id,
                        city=ev.city,
                        station_icao=ev.station.icao,
                        target_date=ev.target_date.isoformat(),
                        horizon_days=ev.horizon_days,
                        bucket_label=bm.bucket.label,
                        side=cand.side,
                        token_id=cand.token_id,
                        shares=exec_shares,
                        entry_vwap=exec_vwap,
                        effective_price=exec_eff_price,
                        model_prob=final_eval.p_side,
                        edge_at_entry=final_eval.net_edge,
                        cost_usd=exec_cost_usd,
                        fee_usd=exec_fee_usd,
                        ensemble_mean=dist.ensemble_mean,
                        ensemble_std=dist.sigma_eff,
                        note=";".join(note_parts),
                        execution_status=self._execution_status_label,
                    )

                    cash_usd = cash_after
                    total_exp += exec_cost_usd
                    event_exp[ev.event_slug] = cur_ev_exp + exec_cost_usd
                    city_exp[city_key] = cur_city_exp + exec_cost_usd
                    open_token_ids.add(cand.token_id)
                    open_condition_ids.add(bm.condition_id)
                    open_event_slugs.add(ev.event_slug)
                    open_region_day_counts[region_day_key] += 1
                    bought_count += 1
                    bought_sides[cand.side] += 1

                    exec_stake_pct = (exec_cost_usd / effective_equity_usd * 100.0) if effective_equity_usd > 0 else 0.0
                    logger.info(
                        "BUY #%d | %s (%s/%s) %s (+%dd) | %s %s | model=%.1f%% vwap=%.4f eff=%.4f spr=%.3f edge=+%.2f%% | "
                        "ens=%.1f±%.1f°%s (bias=%+.1f%s) | eff_eq=$%.2f size=$%.2f (%.2f%%, d2c=$%.0f) shares=%.2f cash=$%.2f",
                        pos_id,
                        ev.city,
                        ev.station.icao,
                        ev.station.synoptic_region,
                        ev.target_date,
                        ev.horizon_days,
                        bm.bucket.label,
                        cand.side,
                        final_eval.p_side * 100.0,
                        exec_vwap,
                        exec_eff_price,
                        final_eval.spread or 0.0,
                        final_eval.net_edge * 100.0,
                        dist.ensemble_mean,
                        dist.sigma_eff,
                        ev.station.unit,
                        dist.station_bias_applied,
                        f", nc={dist.nowcast_delta:+.1f}" if dist.nowcast_delta is not None else "",
                        effective_equity_usd,
                        exec_cost_usd,
                        exec_stake_pct,
                        final_eval.depth_within_2c_usd,
                        exec_shares,
                        cash_after,
                    )

                    await self.tg.notify_buy(
                        city=ev.city,
                        station_icao=ev.station.icao,
                        target_date=ev.target_date.isoformat(),
                        horizon_days=ev.horizon_days,
                        bucket_label=bm.bucket.label,
                        side=cand.side,
                        unit=ev.station.unit,
                        ensemble_mean=dist.ensemble_mean,
                        sigma_eff=dist.sigma_eff,
                        station_bias=dist.station_bias_applied,
                        nowcast_delta=dist.nowcast_delta,
                        observed_max_today=dist.observed_max_today,
                        model_prob=final_eval.p_side,
                        vwap=final_eval.vwap,
                        effective_price=final_eval.effective_price,
                        spread=final_eval.spread,
                        net_edge=final_eval.net_edge,
                        size_usd=final_eval.size_usd,
                        shares=final_eval.shares,
                        fee_usd=final_eval.fee_usd,
                        cash_after=cash_after,
                    )

            logger.info(
                "Итог цикла: открыто=%d (YES=%d, NO=%d), записано SKIP=%d, свободный кэш=$%.2f",
                bought_count,
                bought_sides["YES"],
                bought_sides["NO"],
                skipped_logged,
                cash_usd,
            )

        except WeatherAPIError as exc:
            await self._record_api_error(f"scan_weather_error: {exc}", source="weather")
        except PolymarketAPIError as exc:
            await self._record_api_error(f"scan_poly_error: {exc}", source="polymarket")
        except Exception as exc:
            logger.exception("Непредвиденная ошибка цикла сканирования: %s", exc)
            await self._record_api_error(f"scan_unexpected: {exc}", source="polymarket")

    # ------------------------------------------------------------------
    # Expiration / Resolution Checker (every 15 minutes)
    # ------------------------------------------------------------------
    async def run_resolve_check_once(self) -> int:
        resolved_count = 0
        try:
            open_positions = await self.db.get_open_positions(self.cfg.bot_id)
            if not open_positions:
                return 0

            for pos in open_positions:
                cid = str(pos["condition_id"])
                tid = str(pos["token_id"])
                side = str(pos["side"])
                try:
                    market = await self.poly.get_market_for_resolution(cid)
                except PolymarketAPIError as exc:
                    logger.warning("Ошибка проверки экспирации %s: %s", cid[:16], exc)
                    continue

                if not market:
                    continue

                is_res, settlement, note = parse_market_resolution(market, tid, side)
                if not is_res or settlement is None:
                    continue

                async with self._trade_lock:
                    current_open = await self.db.get_open_positions(self.cfg.bot_id)
                    if not any(int(p["id"]) == int(pos["id"]) for p in current_open):
                        continue
                    payout_usd, pnl_usd, cash_after = await self.db.resolve_position(
                        bot_id=self.cfg.bot_id,
                        position=pos,
                        settlement_price=settlement,
                        note=note,
                    )

                    cost_usd = float(pos["cost_usd"])
                    pnl_pct = (pnl_usd / cost_usd * 100.0) if cost_usd > 0 else 0.0
                    resolved_count += 1

                    logger.info(
                        "RESOLVE #%s | %s %s %s %s | settle=$%.2f payout=$%.2f pnl=%+.2f$ (%.1f%%) | cash=$%.2f",
                        pos["id"],
                        pos["city"],
                        pos["target_date"],
                        pos["bucket_label"],
                        side,
                        settlement,
                        payout_usd,
                        pnl_usd,
                        pnl_pct,
                        cash_after,
                    )

                    await self.tg.notify_resolve(
                        city=str(pos["city"]),
                        target_date=str(pos["target_date"]),
                        horizon_days=int(pos["horizon_days"]),
                        bucket_label=str(pos["bucket_label"]),
                        side=side,
                        settlement_price=settlement,
                        shares=float(pos["shares"]),
                        payout_usd=payout_usd,
                        pnl_usd=pnl_usd,
                        pnl_pct=pnl_pct,
                        cash_after=cash_after,
                    )

            self._consecutive_poly_api_errors = 0
        except PolymarketAPIError as exc:
            await self._record_api_error(f"resolve_error: {exc}", source="polymarket")
        except Exception as exc:
            logger.exception("Непредвиденная ошибка проверки экспирации: %s", exc)
        return resolved_count

    # ------------------------------------------------------------------
    # Realized Kill-Switch & Daily Summary (every 1 minute)
    # ------------------------------------------------------------------
    async def _record_api_error(self, detail: str, *, source: str = "polymarket") -> None:
        if source == "weather":
            self._consecutive_weather_api_errors += 1
            count = self._consecutive_weather_api_errors
            label = "Open-Meteo"
        else:
            self._consecutive_poly_api_errors += 1
            count = self._consecutive_poly_api_errors
            label = "Polymarket"
        logger.error(
            "Критическая ошибка API [%s] (%d/%d): %s",
            label,
            count,
            self.cfg.kill_switch.max_consecutive_api_errors,
            detail,
        )
        if count >= self.cfg.kill_switch.max_consecutive_api_errors:
            await self.run_kill_switch_check_once()

    async def run_kill_switch_check_once(self) -> None:
        """Check realized-PnL Kill-Switch (immune to open bid-ask spreads) and 22:00 daily summary."""
        now_local = datetime.now(self.cfg.tz)
        today_str = now_local.date().isoformat()

        async with self._trade_lock:
            snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
            state = snap["state"]
            realized_equity = float(snap["realized_equity_usd"])

            # Local midnight daily realized equity baseline reset
            last_reset = await self.db.get_meta(self.cfg.bot_id, "daily_reset_date")
            if last_reset != today_str:
                if last_reset is not None:
                    await self.db.update_equity_watermarks(self.cfg.bot_id, daily_start_equity_usd=realized_equity)
                    snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
                    state = snap["state"]
                await self.db.set_meta(self.cfg.bot_id, "daily_reset_date", today_str)

            # Evaluate Kill-Switch strictly on REALIZED PnL + consecutive API errors
            if bool(state["is_active"]):
                ks_reason: str | None = None
                daily_loss_limit_pct = -self.cfg.kill_switch.max_daily_loss_pct * 100.0
                daily_loss_limit_usd = -self.cfg.kill_switch.max_daily_loss_pct * float(snap["daily_start_equity_usd"])
                dd_limit = self.cfg.kill_switch.max_drawdown_pct * 100.0

                if snap["daily_realized_pnl_usd"] <= daily_loss_limit_usd + 1e-9:
                    ks_reason = (
                        f"daily_realized_loss ({snap['daily_realized_pnl_usd']:+.2f}$, "
                        f"{snap['daily_realized_pnl_pct']:+.2f}% <= {daily_loss_limit_pct:.1f}%)"
                    )
                elif snap["realized_drawdown_pct"] >= dd_limit - 1e-9:
                    ks_reason = (
                        f"realized_max_drawdown (-{snap['realized_drawdown_pct']:.2f}% >= {dd_limit:.1f}% "
                        f"from peak ${snap['peak_equity_usd']:,.2f})"
                    )
                elif self._consecutive_weather_api_errors >= self.cfg.kill_switch.max_consecutive_api_errors:
                    ks_reason = (
                        f"weather_api_errors ({self._consecutive_weather_api_errors} consecutive Open-Meteo failures)"
                    )
                elif self._consecutive_poly_api_errors >= self.cfg.kill_switch.max_consecutive_api_errors:
                    ks_reason = (
                        f"polymarket_api_errors ({self._consecutive_poly_api_errors} consecutive Polymarket failures)"
                    )

                if ks_reason is not None:
                    await self.db.set_bot_active(self.cfg.bot_id, False, ks_reason)
                    logger.critical("KILL-SWITCH СРАБОТАЛ: %s", ks_reason)
                    await self.tg.notify_kill_switch(
                        reason=ks_reason,
                        realized_equity_usd=snap["realized_equity_usd"],
                        cash_usd=snap["cash_usd"],
                        daily_realized_pnl_usd=snap["daily_realized_pnl_usd"],
                        daily_realized_pnl_pct=snap["daily_realized_pnl_pct"],
                        peak_equity_usd=snap["peak_equity_usd"],
                        realized_drawdown_pct=snap["realized_drawdown_pct"],
                    )

        # Daily summary at 22:00 (Asia/Tomsk)
        last_summary = await self.db.get_meta(self.cfg.bot_id, "last_daily_summary_date")
        if last_summary is None:
            if (now_local.hour, now_local.minute) >= (
                self.cfg.daily_summary_hour,
                self.cfg.daily_summary_minute + 5,
            ):
                await self.db.set_meta(self.cfg.bot_id, "last_daily_summary_date", today_str)
                last_summary = today_str

        if last_summary != today_str and (now_local.hour, now_local.minute) >= (
            self.cfg.daily_summary_hour,
            self.cfg.daily_summary_minute,
        ):
            since_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
            act = await self.db.get_activity_since(self.cfg.bot_id, since_24h)
            snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
            await self.tg.notify_daily_summary(
                date_label=today_str,
                timezone_name=self.cfg.timezone_name,
                cash_usd=snap["cash_usd"],
                open_positions_count=snap["positions_count"],
                open_positions_cost=snap["positions_cost"],
                open_positions_mid_value=snap["positions_mid_value"],
                realized_equity_usd=snap["realized_equity_usd"],
                mtm_mid_equity_usd=snap["mtm_mid_equity_usd"],
                daily_realized_pnl_usd=snap["daily_realized_pnl_usd"],
                daily_realized_pnl_pct=snap["daily_realized_pnl_pct"],
                total_realized_pnl_usd=snap["total_realized_pnl_usd"],
                total_realized_pnl_pct=snap["total_realized_pnl_pct"],
                realized_drawdown_pct=snap["realized_drawdown_pct"],
                buys_24h=act["buys"],
                resolves_24h=act["resolves"],
                resolve_wins_24h=act["resolve_wins"],
                is_active=bool(snap["state"]["is_active"]),
            )
            await self.db.set_meta(self.cfg.bot_id, "last_daily_summary_date", today_str)

    # ------------------------------------------------------------------
    # Telegram Command Handlers
    # ------------------------------------------------------------------
    async def _cmd_help(self, _args: str) -> str:
        return (
            "🌦 <b>Команды погодного бота v2 (Paper Mode):</b>\n"
            "/status — кэш, баланс по себестоимости + реализ. PnL, справочный MTM по mid\n"
            "/positions — открытые позиции с текущей mid-оценкой\n"
            "/stats — статистика по сделкам, городам и горизонтам (0d/1d/2d)\n"
            "/scan — принудительный скан: топ-5 текущих возможностей\n"
            "/pause — поставить торговлю на паузу\n"
            "/resume — возобновить торговлю"
        )

    async def _cmd_status(self, _args: str) -> str:
        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
        st = snap["state"]
        is_active = bool(st["is_active"])
        status_badge = "🟢 ACTIVE" if is_active else f"⏸ PAUSED ({esc(st.get('pause_reason'))})"
        if self._last_scan_utc is not None:
            last_scan_str = self._last_scan_utc.astimezone(self.cfg.tz).strftime("%Y-%m-%d %H:%M:%S")
        else:
            last_scan_str = "ещё не выполнялся"
        geo_badge = "🔴 BLOCKED" if self._geoblock.get("blocked", True) else "🟢 ALLOWED"
        cal_ok, cal_tot = self.calibrator.calibrated_count()

        return (
            f"🌦 <b>Статус бота</b> (<code>{esc(self.cfg.bot_id)}</code>, Paper Mode)\n\n"
            f"<b>Состояние:</b> {status_badge}\n\n"
            f"<b>1) Свободный кэш:</b> <b>${snap['cash_usd']:,.2f}</b>\n"
            f"<b>2) Баланс по себестоимости (кэш + cost):</b> <b>${snap['realized_equity_usd']:,.2f}</b>\n"
            f"   • В открытых позициях: {snap['positions_count']} шт. на ${snap['positions_cost']:,.2f}\n"
            f"   • Дневной реализ. PnL: <b>{snap['daily_realized_pnl_usd']:+.2f}$ ({snap['daily_realized_pnl_pct']:+.2f}%)</b>\n"
            f"   • Общий реализ. PnL: <b>{snap['total_realized_pnl_usd']:+.2f}$ ({snap['total_realized_pnl_pct']:+.2f}%)</b>\n"
            f"   • Пик / Реализ. просадка: ${snap['peak_equity_usd']:,.2f} (-{snap['realized_drawdown_pct']:.2f}%)\n"
            f"<b>3) MTM-оценка позиций по mid (справочно):</b> ${snap['positions_mid_value']:,.2f} "
            f"({snap['unrealized_mid_pnl_usd']:+.2f}$ / {snap['unrealized_mid_pnl_pct']:+.1f}%) → "
            f"MTM Equity ${snap['mtm_mid_equity_usd']:,.2f}\n\n"
            f"<b>Рынки (0d–2d):</b> {self._last_events_count} событий / {self._last_cities_count} городов\n"
            f"<b>Калибровка станций:</b> {cal_ok}/{cal_tot}\n"
            f"<b>Последний скан ({esc(self.cfg.timezone_name)}):</b> <code>{esc(last_scan_str)}</code>\n"
            f"<b>Ошибки API подряд:</b> weather={self._consecutive_weather_api_errors}, "
            f"poly={self._consecutive_poly_api_errors} / {self.cfg.kill_switch.max_consecutive_api_errors}\n"
            f"<b>Geoblock:</b> {geo_badge} ({esc(self._geoblock.get('country'))})"
        )

    async def _cmd_positions(self, _args: str) -> str:
        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
        marked = snap["marked_positions"]
        if not marked:
            return "📭 Открытых виртуальных позиций сейчас нет."

        lines = [f"📂 <b>Открытые позиции ({len(marked)} шт., оценка по mid):</b>\n"]
        total_cost = 0.0
        total_shares = 0.0
        for pos, mid, mtm_val in marked:
            cost = float(pos["cost_usd"])
            shares = float(pos["shares"])
            total_cost += cost
            total_shares += shares
            unr_pnl = mtm_val - cost
            unr_pct = (unr_pnl / cost * 100.0) if cost > 0 else 0.0
            win_line = format_position_win_potential_line(shares=shares, cost_usd=cost)
            lines.append(
                f"• <b>{esc(pos['city'])}</b> {esc(pos['target_date'])} (+{int(pos['horizon_days'])}d) | "
                f"<b>{esc(pos['bucket_label'])}</b> [<b>{esc(pos['side'])}</b>]\n"
                f"  Вход: VWAP ${float(pos['entry_vwap']):.3f} (мод {float(pos['model_prob'])*100:.1f}%, "
                f"edge +{float(pos['edge_at_entry'])*100:.1f}%)\n"
                f"  Mid: ${mid:.3f} | Себест.: ${cost:.2f} → MTM ${mtm_val:.2f} "
                f"(<b>{unr_pnl:+.2f}$ / {unr_pct:+.1f}%</b>)\n"
                f"  {win_line}"
            )
        lines.append(
            f"\n<b>Себест. позиций:</b> ${snap['positions_cost']:,.2f} | "
            f"<b>MTM (mid):</b> ${snap['positions_mid_value']:,.2f} | "
            f"<b>Кэш:</b> ${snap['cash_usd']:,.2f}\n"
            f"{format_positions_portfolio_summary(total_cost_usd=total_cost, total_shares=total_shares)}"
        )
        return "\n".join(lines)

    async def _cmd_stats(self, _args: str) -> str:
        stats = await self.db.get_stats(self.cfg.bot_id)
        resolved = stats["total_resolved"]
        wins = stats["wins"]
        winrate = (wins / resolved * 100.0) if resolved > 0 else 0.0

        lines = [
            f"📈 <b>Статистика</b> (<code>{esc(self.cfg.bot_id)}</code>)\n",
            f"<b>Всего покупок (BUY):</b> {stats['total_buys']} (объём ${stats['total_volume_usd']:,.2f}, fee ${stats['total_fees_usd']:.2f})",
            f"<b>Средний edge при входе:</b> +{stats['avg_entry_edge']*100:.2f}%",
            f"<b>Рассчитано сделок:</b> {resolved} (WIN: {wins} / LOSS: {stats['losses']})",
            f"<b>Винрейт:</b> {winrate:.1f}%",
            f"<b>Реализованный PnL:</b> <b>{stats['total_pnl_usd']:+.2f}$</b>",
        ]

        if stats["by_horizon"]:
            lines.append("\n<b>Разбивка по горизонту:</b>")
            for row in stats["by_horizon"]:
                h_trades = int(row["trades"])
                h_wins = int(row["wins"] or 0)
                h_wr = (h_wins / h_trades * 100.0) if h_trades > 0 else 0.0
                lines.append(
                    f"• <code>+{int(row['horizon_days'])}d</code>: {h_trades} сд. | WR {h_wr:.0f}% | "
                    f"edge +{float(row['avg_edge'] or 0)*100:.1f}% | PnL <b>{float(row['pnl_usd']):+.2f}$</b>"
                )

        if stats["by_city"]:
            lines.append("\n<b>Разбивка по городам:</b>")
            for row in stats["by_city"][:15]:
                c_trades = int(row["trades"])
                c_wins = int(row["wins"] or 0)
                c_wr = (c_wins / c_trades * 100.0) if c_trades > 0 else 0.0
                lines.append(
                    f"• {esc(row['city'])}: {c_trades} сд. | WR {c_wr:.0f}% | "
                    f"PnL <b>{float(row['pnl_usd']):+.2f}$</b>"
                )

        if not resolved:
            lines.append("\n<i>Рассчитанных сделок пока нет — статистика по городам и горизонтам появится после первой экспирации.</i>")

        return "\n".join(lines)

    async def _cmd_scan(self, _args: str) -> str:
        snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
        total_exp, event_exp = await self.db.get_exposure_summary(self.cfg.bot_id)
        city_exp = await self.db.get_city_exposure_summary(self.cfg.bot_id)
        open_positions = [m[0] for m in snap["marked_positions"]]
        open_tids = {str(p["token_id"]) for p in open_positions}
        open_cids = {str(p["condition_id"]) for p in open_positions}
        open_events = {str(p["event_slug"]) for p in open_positions}
        open_region_day_counts = self._build_region_day_counts(open_positions)

        events, opportunities, meta = await self.scan_opportunities(
            current_equity_usd=snap["effective_equity_usd"],
            cash_usd=snap["cash_usd"],
            total_exposure_usd=total_exp,
            event_exposure_map=event_exp,
            open_token_ids=open_tids,
            open_condition_ids=open_cids,
            open_event_slugs=open_events,
            city_exposure_map=city_exp,
            open_region_day_counts=dict(open_region_day_counts),
            force_forecast_refresh=False,
            save_calibration_cache=True,
        )

        # Rank clean opportunities (not blocked by suspect edge or bad spread) in price corridor first
        ranked = [
            c
            for c in opportunities
            if c.evaluation.vwap is not None
            and c.evaluation.net_edge is not None
            and c.evaluation.action not in ("SKIP_SPREAD", "SKIP_SUSPECT_EDGE")
            and self.cfg.min_vwap_price <= c.evaluation.vwap <= self.cfg.max_vwap_price
        ]
        if not ranked:
            ranked = [c for c in opportunities if c.evaluation.net_edge is not None]

        top5 = ranked[:5]
        lines = [
            f"🔎 <b>Топ-5 возможностей сейчас</b> "
            f"(событий: {len(events)}, городов: {self._last_cities_count}, "
            f"калибр: {meta['calibrated_stations']}/{meta['total_active_stations']})\n"
        ]
        if not top5:
            lines.append("Подходящих кандидатов в текущем скане не найдено.")
            return "\n".join(lines)

        for idx, c in enumerate(top5, 1):
            ev = c.event
            bm = c.market
            er = c.evaluation
            dist = c.distribution
            unit_sym = f"°{ev.station.unit}"
            edge_pct = (er.net_edge or 0.0) * 100.0
            vwap = er.vwap or 0.0
            badge = "✅ BUY" if er.eligible else f"⏸ {esc(er.action)}"
            spr_txt = f", spr {er.spread:.2f}" if er.spread is not None else ""
            nc_txt = f", nc {dist.nowcast_delta:+.1f}" if dist.nowcast_delta is not None else ""
            lines.append(
                f"{idx}. <b>{esc(ev.city)}</b> {esc(ev.target_date.isoformat())} (+{ev.horizon_days}d) — "
                f"<b>{esc(bm.bucket.label)}</b> [<b>{esc(c.side)}</b>] ({badge})\n"
                f"   Модель: <b>{er.p_side*100:.1f}%</b> vs VWAP: <b>{vwap*100:.1f}%</b>{spr_txt} | "
                f"Edge: <b>{edge_pct:+.2f}%</b>\n"
                f"   Прогноз: {dist.ensemble_mean:.1f}±{dist.sigma_eff:.1f}{unit_sym} "
                f"(bias {dist.station_bias_applied:+.1f}{nc_txt})"
            )
        return "\n".join(lines)

    async def _cmd_pause(self, _args: str) -> str:
        async with self._trade_lock:
            await self.db.set_bot_active(self.cfg.bot_id, False, "manual_pause")
        logger.info("Бот поставлен на ручную паузу через Telegram")
        return "⏸ Бот поставлен на паузу. Новые покупки отключены; экспирация открытых позиций продолжает отслеживаться."

    async def _cmd_resume(self, _args: str) -> str:
        async with self._trade_lock:
            snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
            prev_reason = str(snap["state"].get("pause_reason") or "")
            realized_eq = float(snap["realized_equity_usd"])
            reset_note = ""
            if "daily" in prev_reason:
                await self.db.update_equity_watermarks(self.cfg.bot_id, daily_start_equity_usd=realized_eq)
                reset_note = f"\nБаза дневного реализ. PnL обновлена до ${realized_eq:,.2f}."
            elif "drawdown" in prev_reason:
                await self.db.update_equity_watermarks(self.cfg.bot_id, peak_equity_usd=realized_eq)
                reset_note = f"\nПик реализ. капитала обновлён до ${realized_eq:,.2f}."
            self._consecutive_api_errors = 0
            await self.db.set_bot_active(self.cfg.bot_id, True, None)
        logger.info("Работа бота возобновлена через Telegram")
        return f"🟢 Торговля возобновлена (Paper Mode).{reset_note}"

    # ------------------------------------------------------------------
    # Background Loops & Run Entrypoints
    # ------------------------------------------------------------------
    async def _sleep_cancelable(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _scan_loop(self) -> None:
        while not self._stop_event.is_set():
            await self.run_scan_and_trade_once()
            await self._sleep_cancelable(self.cfg.scan_interval_seconds)

    async def _resolve_loop(self) -> None:
        while not self._stop_event.is_set():
            await self.run_resolve_check_once()
            await self._sleep_cancelable(self.cfg.resolve_interval_seconds)

    async def _kill_switch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_kill_switch_check_once()
            except Exception as exc:
                logger.exception("Ошибка цикла kill-switch: %s", exc)
            await self._sleep_cancelable(self.cfg.kill_switch_interval_seconds)

    async def run_forever(self) -> None:
        await self.start_clients(connect_db=True, start_tg=True)

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
            except NotImplementedError:
                pass

        try:
            try:
                self._geoblock = await self.poly.check_geoblock()
            except Exception as exc:
                logger.warning("Не удалось проверить geoblock: %s", exc)

            events: list[TemperatureEvent] = []
            try:
                events, _ = await self.discover_events()
            except Exception as exc:
                logger.warning("Ошибка первичного поиска погодных рынков: %s", exc)

            # Run initial station bias calibration before startup notification so counts are accurate
            active_stations = list({e.station.icao: e.station for e in events}.values()) if events else self.stations.all_stations()
            try:
                await self.calibrator.refresh_if_needed(active_stations, force=False, save_to_disk=True)
            except Exception as exc:
                logger.warning("Ошибка первичной калибровки станций (используем fallback): %s", exc)

            cal_ok, cal_tot = self.calibrator.calibrated_count([s.icao for s in active_stations])
            cities_list = sorted({e.city for e in events})
            logger.info(
                "Старт %s v2 [%s | proxy=%s] | Geoblock=%s (%s/%s) | Калибровка: %d/%d | "
                "Активных событий (0d-2d): %d (%d бакетов) в %d городах: %s",
                self.cfg.bot_id,
                self.cfg.execution_mode,
                mask_proxy_url(self.cfg.proxy_url) or "direct",
                "BLOCKED" if self._geoblock.get("blocked") else "ALLOWED",
                self._geoblock.get("country"),
                self._geoblock.get("ip"),
                cal_ok,
                cal_tot,
                self._last_events_count,
                self._last_buckets_count,
                self._last_cities_count,
                ", ".join(cities_list),
            )

            snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
            await self.tg.notify_startup(
                bot_id=self.cfg.bot_id,
                geoblock=self._geoblock,
                cash_usd=snap["cash_usd"],
                realized_equity_usd=snap["realized_equity_usd"],
                active_events_count=self._last_events_count,
                active_cities_count=self._last_cities_count,
                active_buckets_count=self._last_buckets_count,
                calibrated_count=cal_ok,
                total_stations_count=cal_tot,
                is_active=bool(snap["state"]["is_active"]),
                pause_reason=snap["state"].get("pause_reason"),
            )

            tasks = [
                asyncio.create_task(self._scan_loop(), name="scan_loop"),
                asyncio.create_task(self._resolve_loop(), name="resolve_loop"),
                asyncio.create_task(self._kill_switch_loop(), name="kill_switch_loop"),
                asyncio.create_task(self.tg.run_polling_loop(self._stop_event), name="tg_polling"),
            ]
            await self._stop_event.wait()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await self.close_clients()

    async def run_dry_run(self) -> int:
        """Live read-only verification against Gamma, IEM+Open-Meteo calibration, HRRR/ICON-D2/NWS, METAR, CLOB."""
        await self.start_clients(connect_db=False, start_tg=False)
        try:
            geoblock = await self.poly.check_geoblock()
            print(
                f"[DRY-RUN] Geoblock: blocked={geoblock['blocked']} "
                f"ip={geoblock['ip']} country={geoblock['country']} region={geoblock['region']}"
            )

            events, opportunities, meta = await self.scan_opportunities(
                current_equity_usd=self.cfg.initial_balance_usd,
                cash_usd=self.cfg.initial_balance_usd,
                total_exposure_usd=0.0,
                event_exposure_map={},
                open_token_ids=set(),
                open_condition_ids=set(),
                open_event_slugs=set(),
                force_forecast_refresh=True,
                save_calibration_cache=False,
            )

            cities = sorted({e.city for e in events})
            action_counts = Counter(c.evaluation.action for c in opportunities)
            eligible = [c for c in opportunities if c.evaluation.eligible]
            eligible_sides = Counter(c.side for c in eligible)

            print(
                f"[DRY-RUN] Active events (0d-2d): {len(events)} | Buckets: {sum(len(e.markets) for e in events)} "
                f"| Cities ({len(cities)}): {', '.join(cities)}"
            )
            print(
                f"[DRY-RUN] Calibration: {meta['calibrated_stations']}/{meta['total_active_stations']} stations "
                f"| High-res stations: {meta['highres_stations']} | 0d Nowcast events: {meta['nowcast_events']}"
            )
            print(
                f"[DRY-RUN] Open-Meteo ok={meta['forecasts_ok']} err={meta['forecasts_err']} "
                f"| CLOB books={meta['books_fetched']} | Max prob sum err={meta['max_prob_sum_err']:.2e}"
            )
            print(
                f"[DRY-RUN] Candidate actions: {dict(action_counts)} | "
                f"Eligible BUY={len(eligible)} (YES={eligible_sides['YES']}, NO={eligible_sides['NO']})"
            )

            # Sample calibration stats for key stations
            print("\n[DRY-RUN] Sample Station Calibration (bias = fact - global_forecast):")
            for icao in ("KDAL", "KLGA", "EGLC", "EDDM", "KORD", "RPLL", "LFPB", "RJTT"):
                st = self.stations.get_by_icao(icao)
                if st:
                    bs = self.calibrator.get_station_stats(st)
                    rmse_s = f"{bs.rmse:.2f}" if bs.rmse is not None else "fallback"
                    print(
                        f"  {st.city:12s} ({icao}): bias={bs.bias:+.2f}°{st.unit} "
                        f"rmse={rmse_s} samples={bs.samples} cal={bs.calibrated}"
                    )

            print("\n[DRY-RUN] Top 10 Eligible BUY Signals (capped at 5/cycle and 1/event in live):")
            seen_ev: set[str] = set()
            shown = 0
            for c in eligible:
                ev = c.event
                er = c.evaluation
                bm = c.market
                dist = c.distribution
                unit_sym = f"°{ev.station.unit}"
                dup_mark = " (2nd_in_event)" if ev.event_slug in seen_ev else ""
                seen_ev.add(ev.event_slug)
                nc_s = f" nc={dist.nowcast_delta:+.1f}" if dist.nowcast_delta is not None else ""
                print(
                    f"  {shown+1:2d}. [BUY{dup_mark:14s}] {ev.city:13s} ({ev.station.icao}) "
                    f"{ev.target_date} (+{ev.horizon_days}d) | {bm.bucket.label:14s} {c.side:3s} | "
                    f"mod={er.p_side*100:5.1f}% vwap={er.vwap:.4f} spr={er.spread:.3f} edge={er.net_edge*100:+5.2f}% | "
                    f"fc={dist.ensemble_mean:.1f}±{dist.sigma_eff:.1f}{unit_sym} (b={dist.station_bias_applied:+.1f}{nc_s}) | "
                    f"size=${er.size_usd:.2f} (d2c=${er.depth_within_2c_usd:.0f})"
                )
                shown += 1
                if shown >= 10:
                    break
            return 0
        finally:
            await self.close_clients()


def setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Polymarket Paper Mode Weather Trading Bot v2")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--env", default=None, help="Path to .env file")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run a single live read-only scan without DB writes or Telegram alerts",
    )
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = parse_args()
    cfg = load_config(config_path=args.config, env_path=args.env)
    setup_logging(cfg.log_level)

    base_dir = Path(args.config).resolve().parent if args.config else Path.cwd()
    stations_path = Path(cfg.stations_path)
    if not stations_path.is_absolute():
        stations_path = base_dir / stations_path
    stations = StationRegistry.from_file(stations_path)

    bot = PolyWeatherBot(cfg=cfg, stations=stations)
    try:
        if args.dry_run:
            return asyncio.run(bot.run_dry_run())
        asyncio.run(bot.run_forever())
        return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
