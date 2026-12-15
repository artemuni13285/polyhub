from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from .buckets import TempBucket, validate_bucket_partition

_SQRT2 = math.sqrt(2.0)
_MODEL_KEY_RE = re.compile(r"^temperature_2m(?:_member\d+)?_(.+)$")


class ProbabilityValidationError(ValueError):
    """Raised when bucket probabilities fail integrity checks (e.g. sum != 1.0)."""


def normal_cdf(z: float) -> float:
    """Standard normal cumulative distribution function Phi(z)."""
    if math.isinf(z):
        return 1.0 if z > 0 else 0.0
    return 0.5 * (1.0 + math.erf(z / _SQRT2))


def round_half_up(value: float) -> int:
    """Round to nearest integer, with exact .5 rounded up (Polymarket METAR rule)."""
    return int(math.floor(value + 0.5))


def is_mean_inside_bucket(ens_mean: float, bucket: TempBucket) -> bool:
    """Return True if the model's ensemble_mean falls inside `bucket` ([low, high)).

    For finite buckets (`exact` / `range`), this is equivalent to
    `abs(ens_mean - bucket_center) < 0.5 * bucket_width` (with half-open `[low, high)` matching
    METAR round_half_up conventions). For tail buckets (`below` / `above`), checks whether
    `ens_mean` lies inside `(-inf, high)` or `[low, +inf)`.
    """
    if math.isinf(bucket.low) and bucket.low < 0:
        return ens_mean < bucket.high
    if math.isinf(bucket.high) and bucket.high > 0:
        return ens_mean >= bucket.low
    return bucket.low <= ens_mean < bucket.high


def nowcast_decay_weight(
    hour: int,
    metar_hour: int,
    near_hours: int = 3,
    near_weight: float = 0.85,
    far_weight: float = 0.15,
) -> float:
    """Compute decaying weight for 0d METAR nowcast shift from `metar_hour` to end of day (23:00)."""
    dt_h = max(0, hour - metar_hour)
    if dt_h <= near_hours:
        return near_weight
    end_of_near = metar_hour + near_hours
    span = max(1, 23 - end_of_near)
    frac = min(1.0, (hour - end_of_near) / float(span))
    return near_weight - (near_weight - far_weight) * frac


@dataclass(slots=True)
class EnsembleDistribution:
    bucket_probs: dict[str, float]
    ensemble_mean: float
    ensemble_std: float  # raw spread across model members
    sigma_model: float  # structural horizon uncertainty floor / station RMSE
    sigma_eff: float  # total effective std = sqrt(ensemble_std^2 + sigma_model^2)
    total_members: int
    models_used: tuple[str, ...]
    highres_models_used: tuple[str, ...]
    station_bias_applied: float
    nowcast_delta: float | None
    observed_max_today: float | None
    remaining_ensemble_mean: float | None
    sigma_for_no: float = 0.0
    bucket_probs_no: dict[str, float] = field(default_factory=dict)


def extract_calibrated_daily_maxes(
    *,
    open_meteo_payload: Mapping[str, Any],
    target_date: date,
    horizon_days: int,
    station_bias: float = 0.0,
    highres_hourly: Mapping[str, Mapping[str, float]] | None = None,
    highres_blend_weight: float = 0.35,
    now_local: datetime | None = None,
    observed_max_today: float | None = None,
    current_metar_temp: float | None = None,
    latest_metar_local: datetime | None = None,
    nowcast_delta_bounds: tuple[float, float] = (-4.0, 5.0),
    nowcast_near_weight: float = 0.85,
    nowcast_far_weight: float = 0.15,
    nowcast_near_hours: int = 3,
    nowcast_min_local_hour: int = 11,
    min_full_day_hours: int = 18,
) -> tuple[list[tuple[float, float]], float | None, float | None, tuple[str, ...], tuple[str, ...]]:
    """Build calibrated weighted daily maximum samples combining global ensembles, regional high-res, and 0d nowcast.

    Pipeline:
      1) Extract hourly curves for `target_date` from global ensemble models (ECMWF, GFS, ICON)
         and shift each global ensemble hour by `station_bias` (empirically calibrated fact - global).
      2) Extract hourly curves for `target_date` from regional high-res models (US HRRR/NBM/NWS,
         EU ICON-D2/UKMO-2km/AROME/ICON-EU) without applying coarse global bias.
      3) On `0d` with a fresh routine METAR (`current_metar_temp` & `latest_metar_local`), compute:
             delta = clamp(current_metar_temp - blended_mean_at_metar_hour, bounds)
         and apply `weight(h) * delta` (0.85 within 3h, linearly decaying to 0.40 by 23:00)
         to all remaining forecast hours BEFORE computing each member's daily maximum.
      4) On `0d` with `observed_max_today`, enforce `daily_max = max(observed_max_today, shifted_remaining_max)`.
      5) Assign clean model weights: global ensembles share `(1 - highres_weight)` equally across
         models (or 100% if no high-res models cover `target_date`); available high-res models
         share `highres_weight` equally.

    Returns:
      (weighted_daily_maxes, remaining_mean, nowcast_delta, global_models_used, highres_models_used)
    """
    hourly = open_meteo_payload.get("hourly")
    if not isinstance(hourly, Mapping):
        return [], None, None, (), ()

    times = hourly.get("time")
    if not isinstance(times, list) or not times:
        return [], None, None, (), ()

    day_prefix = target_date.isoformat()
    day_hour_indices: list[tuple[int, int, str]] = []
    for i, ts in enumerate(times):
        if isinstance(ts, str) and ts.startswith(day_prefix) and len(ts) >= 13:
            try:
                hr = int(ts[11:13])
            except ValueError:
                continue
            day_hour_indices.append((i, hr, ts[:16]))

    if not day_hour_indices:
        return [], None, None, (), ()

    use_metar_floor = horizon_days == 0 and observed_max_today is not None
    current_hour = now_local.hour if (use_metar_floor and now_local is not None) else 0

    # Collect hourly dict {hour: temp} for every global ensemble member (bias-shifted)
    global_curves: dict[str, list[dict[int, float]]] = {}
    for key, series in hourly.items():
        if key == "time" or not isinstance(series, list) or not key.startswith("temperature_2m"):
            continue
        m = _MODEL_KEY_RE.match(key)
        model_name = m.group(1) if m else "default"

        curve: dict[int, float] = {}
        for idx, hr, _ts_iso in day_hour_indices:
            if idx < len(series) and series[idx] is not None:
                curve[hr] = float(series[idx]) + station_bias

        if not use_metar_floor and len(curve) < min_full_day_hours:
            continue
        if curve:
            global_curves.setdefault(model_name, []).append(curve)

    if not global_curves:
        return [], None, None, (), ()

    # Collect hourly dict {hour: temp} for regional high-res deterministic models
    # Apply station_bias uniformly to BOTH global ensembles (65%) and high-res (35%)
    # to prevent artificial bimodality and inflated ens_std.
    hr_curves: dict[str, dict[int, float]] = {}
    if highres_hourly:
        for hr_model, ts_map in highres_hourly.items():
            if not isinstance(ts_map, Mapping):
                continue
            curve = {}
            for _idx, hr, ts_iso in day_hour_indices:
                v = ts_map.get(ts_iso)
                if v is not None:
                    curve[hr] = float(v) + station_bias
            # Require adequate coverage of the day (or remaining hours on 0d)
            if use_metar_floor:
                rem_hrs = [h for h in curve if h >= current_hour]
                if rem_hrs:
                    hr_curves[hr_model] = curve
            else:
                if len(curve) >= min_full_day_hours:
                    hr_curves[hr_model] = curve

    # Build weighted hourly member list: (weight, curve_dict)
    num_global = len(global_curves)
    num_hr = len(hr_curves)
    hr_total_w = highres_blend_weight if (num_hr > 0 and 0.0 < highres_blend_weight < 1.0) else 0.0
    global_total_w = 1.0 - hr_total_w

    weighted_curves: list[tuple[float, dict[int, float]]] = []
    for members in global_curves.values():
        w = global_total_w / (num_global * len(members))
        for curve in members:
            weighted_curves.append((w, curve))

    if hr_total_w > 0.0:
        w_hr = hr_total_w / num_hr
        for curve in hr_curves.values():
            weighted_curves.append((w_hr, curve))

    # Live 0d Nowcast delta computation — STRICTLY during daytime local hours (local_hour >= 11)
    # so overnight radiative cooling (01:00-08:00) never drags down the afternoon daily peak.
    nowcast_delta: float | None = None
    metar_hour: int | None = None
    if (
        horizon_days == 0
        and current_metar_temp is not None
        and latest_metar_local is not None
        and latest_metar_local.date() == target_date
    ):
        # Round observation timestamp to closest integer local hour (e.g. 10:53 -> 11)
        rounded_hr = latest_metar_local.hour + (1 if latest_metar_local.minute >= 30 else 0)
        cand_metar_hour = max(0, min(23, rounded_hr))
        local_hr_ok = now_local is None or now_local.hour >= nowcast_min_local_hour
        if cand_metar_hour >= nowcast_min_local_hour and local_hr_ok:
            metar_hour = cand_metar_hour
            num_val = 0.0
            den_w = 0.0
            for w, curve in weighted_curves:
                v = curve.get(metar_hour)
                if v is None:
                    # Fallback to nearest available hour within +-1h
                    v = curve.get(max(0, metar_hour - 1)) if metar_hour > 0 else curve.get(1)
                if v is not None:
                    num_val += w * v
                    den_w += w
            if den_w > 0.0:
                model_at_metar_hr = num_val / den_w
                raw_delta = float(current_metar_temp) - model_at_metar_hr
                lo_b, hi_b = nowcast_delta_bounds
                nowcast_delta = max(lo_b, min(hi_b, raw_delta))

    # Extract each member's daily maximum (with 0d nowcast shift + METAR observed max floor)
    weighted_maxes: list[tuple[float, float]] = []
    rem_samples: list[tuple[float, float]] = []

    for w, curve in weighted_curves:
        if use_metar_floor:
            rem_vals: list[float] = []
            for hr, val in curve.items():
                if hr < current_hour:
                    continue
                shifted = val
                if nowcast_delta is not None and metar_hour is not None:
                    decay_w = nowcast_decay_weight(
                        hour=hr,
                        metar_hour=metar_hour,
                        near_hours=nowcast_near_hours,
                        near_weight=nowcast_near_weight,
                        far_weight=nowcast_far_weight,
                    )
                    shifted = val + decay_w * nowcast_delta
                rem_vals.append(shifted)

            if rem_vals:
                rem_max = max(rem_vals)
                rem_samples.append((w, rem_max))
                daily_max = max(float(observed_max_today), rem_max)
            else:
                daily_max = float(observed_max_today)
            weighted_maxes.append((daily_max, w))
        else:
            if curve:
                weighted_maxes.append((max(curve.values()), w))

    # Normalize weights to guard against floating drift
    total_w = sum(w for _, w in weighted_maxes)
    if total_w <= 0.0:
        return [], None, nowcast_delta, (), ()
    weighted_maxes = [(val, w / total_w) for val, w in weighted_maxes]

    rem_mean: float | None = None
    if rem_samples:
        rem_w_sum = sum(w for w, _ in rem_samples)
        if rem_w_sum > 0.0:
            rem_mean = sum(w * v for w, v in rem_samples) / rem_w_sum

    return (
        weighted_maxes,
        rem_mean,
        nowcast_delta,
        tuple(sorted(global_curves.keys())),
        tuple(sorted(hr_curves.keys())),
    )


def compute_bucket_probabilities_from_weighted(
    *,
    buckets: Sequence[TempBucket],
    weighted_members: Sequence[tuple[float, float]],
    sigma_model: float,
    prob_sum_tolerance: float = 1e-4,
    models_used: tuple[str, ...] = (),
    highres_models_used: tuple[str, ...] = (),
    station_bias_applied: float = 0.0,
    nowcast_delta: float | None = None,
    observed_max_today: float | None = None,
    remaining_ensemble_mean: float | None = None,
    station_rmse: float | None = None,
    sigma_tight_floor: float | None = None,
) -> EnsembleDistribution:
    """Integrate Gaussian-smoothed mixture over exact bucket bounds.

    Each member mu_i with weight w_i gets kernel N(mu_i, sigma_model^2).
    By the law of total variance, the mixture standard deviation equals:
        sigma_eff = sqrt(sigma_ens^2 + sigma_model^2)
    and the sum across any contiguous bucket partition of (-inf, +inf) is identically 1.0.

    For NO-side pricing, eliminates the "sigma inflation paradox" by also evaluating a
    tighter Gaussian with:
        sigma_for_no = min(sigma_eff, max(station_rmse, floor_tight))
    and setting conservative `P_cons(NO) = min(1 - P_mix(YES), 1 - P_tight(YES))`.
    """
    if sigma_model <= 0.0:
        raise ProbabilityValidationError(f"sigma_model must be positive, got {sigma_model}")

    ok, reason = validate_bucket_partition(buckets)
    if not ok:
        raise ProbabilityValidationError(f"Invalid bucket partition: {reason}")

    if not weighted_members:
        raise ProbabilityValidationError("No ensemble members available")

    w_sum = sum(w for _, w in weighted_members)
    if w_sum <= 0.0:
        raise ProbabilityValidationError("Member weights sum to zero")
    norm_members = [(float(mu), float(w) / w_sum) for mu, w in weighted_members]

    ens_mean = sum(mu * w for mu, w in norm_members)
    ens_var = sum(w * (mu - ens_mean) ** 2 for mu, w in norm_members)
    ens_std = math.sqrt(max(0.0, ens_var))
    sigma_eff = math.hypot(ens_std, sigma_model)

    if sigma_tight_floor is not None and sigma_tight_floor > 0.0:
        tight_base = max(float(station_rmse or 0.0), float(sigma_tight_floor))
        sigma_for_no = min(sigma_eff, tight_base)
    elif station_rmse is not None and station_rmse > 0.0:
        sigma_for_no = min(sigma_eff, float(station_rmse))
    else:
        sigma_for_no = sigma_eff
    sigma_for_no = max(1e-6, sigma_for_no)

    probs: dict[str, float] = {}
    probs_no: dict[str, float] = {}
    for b in buckets:
        p_bucket = 0.0
        for mu, w in norm_members:
            cdf_hi = 1.0 if (math.isinf(b.high) and b.high > 0) else normal_cdf((b.high - mu) / sigma_model)
            cdf_lo = 0.0 if (math.isinf(b.low) and b.low < 0) else normal_cdf((b.low - mu) / sigma_model)
            p_bucket += w * max(0.0, cdf_hi - cdf_lo)
        probs[b.label] = p_bucket

        # Conservative NO probability: never inflated by wide sigma near center OR tight sigma in tails
        cdf_hi_t = 1.0 if (math.isinf(b.high) and b.high > 0) else normal_cdf((b.high - ens_mean) / sigma_for_no)
        cdf_lo_t = 0.0 if (math.isinf(b.low) and b.low < 0) else normal_cdf((b.low - ens_mean) / sigma_for_no)
        p_yes_tight = max(0.0, cdf_hi_t - cdf_lo_t)
        p_no_base = max(0.0, 1.0 - p_bucket)
        p_no_tight = max(0.0, 1.0 - p_yes_tight)
        probs_no[b.label] = min(p_no_base, p_no_tight)

    prob_sum = sum(probs.values())
    if abs(prob_sum - 1.0) > prob_sum_tolerance:
        raise ProbabilityValidationError(
            f"Bucket probability sum {prob_sum:.6f} deviates from 1.0 by more than {prob_sum_tolerance}"
        )

    return EnsembleDistribution(
        bucket_probs=probs,
        ensemble_mean=ens_mean,
        ensemble_std=ens_std,
        sigma_model=sigma_model,
        sigma_eff=sigma_eff,
        total_members=len(norm_members),
        models_used=models_used,
        highres_models_used=highres_models_used,
        station_bias_applied=station_bias_applied,
        nowcast_delta=nowcast_delta,
        observed_max_today=observed_max_today,
        remaining_ensemble_mean=remaining_ensemble_mean,
        sigma_for_no=sigma_for_no,
        bucket_probs_no=probs_no,
    )


def compute_bucket_probabilities(
    buckets: Sequence[TempBucket],
    member_maxes_by_model: Mapping[str, Sequence[float]],
    sigma: float,
    weighting: str = "equal_model",
    prob_sum_tolerance: float = 1e-4,
    observed_max_today: float | None = None,
    remaining_ensemble_mean: float | None = None,
) -> EnsembleDistribution:
    """Convenience helper accepting `{model: [member_maxes...]}` directly."""
    valid_models = {
        model: [float(v) for v in vals]
        for model, vals in member_maxes_by_model.items()
        if vals
    }
    if not valid_models:
        raise ProbabilityValidationError("No ensemble members available")

    weighted: list[tuple[float, float]] = []
    if weighting == "equal_member":
        total = sum(len(vals) for vals in valid_models.values())
        w = 1.0 / total
        for vals in valid_models.values():
            for v in vals:
                weighted.append((v, w))
    else:
        num_models = len(valid_models)
        for vals in valid_models.values():
            w = 1.0 / (num_models * len(vals))
            for v in vals:
                weighted.append((v, w))

    return compute_bucket_probabilities_from_weighted(
        buckets=buckets,
        weighted_members=weighted,
        sigma_model=sigma,
        prob_sum_tolerance=prob_sum_tolerance,
        models_used=tuple(sorted(valid_models.keys())),
        observed_max_today=observed_max_today,
        remaining_ensemble_mean=remaining_ensemble_mean,
    )
