"""Negative Binomial count model with US Eastern hourly intensity profile & Bayesian pace shrinkage."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    ET_TZ = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    ET_TZ = timezone(timedelta(hours=-5))


@dataclass(slots=True)
class CountBucketBounds:
    """Discrete integer range `[lower, upper]` (inclusive; `upper=None` means open upper tail `[lower, +inf)`)."""

    label: str
    lower: int
    upper: int | None


@dataclass(slots=True)
class HourlyIntensityProfile:
    """Calibrated US Eastern hourly posting rates and Negative Binomial overdispersion `k`."""

    tracker_key: str
    # 24 weekday rates + 24 weekend rates (posts per hour in US Eastern time)
    weekday_rates: list[float] = field(default_factory=lambda: [1.5] * 24)
    weekend_rates: list[float] = field(default_factory=lambda: [1.5] * 24)
    overall_hourly_rate: float = 1.5
    daily_dispersion_k: float = 4.0  # Smaller k = heavier bursty tails (Var = mu + mu^2/k)
    history_days: float = 0.0
    sample_posts: int = 0

    def rate_at(self, dt_utc: datetime) -> float:
        et = dt_utc.astimezone(ET_TZ)
        h = et.hour
        if et.weekday() >= 5:
            return max(0.02, self.weekend_rates[h])
        return max(0.02, self.weekday_rates[h])

    def expected_count_between(self, start_utc: datetime, end_utc: datetime) -> float:
        """Integrate `lambda(h, is_weekend)` accurately across arbitrary fractional-hour UTC intervals."""
        if end_utc <= start_utc:
            return 0.0
        total = 0.0
        cur = start_utc.astimezone(timezone.utc)
        stop = end_utc.astimezone(timezone.utc)
        while cur < stop:
            next_hour = (cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
            seg_end = min(next_hour, stop)
            frac_h = (seg_end - cur).total_seconds() / 3600.0
            total += frac_h * self.rate_at(cur)
            cur = seg_end
        return total


@dataclass(slots=True)
class WindowForecast:
    current_count: int
    hours_elapsed: float
    hours_remaining: float
    expected_elapsed_profile: float
    expected_remaining_profile: float
    pace_multiplier: float
    shrinkage_weight: float
    remaining_mean: float
    remaining_std: float
    dispersion_k: float
    proj_mean: float
    proj_std: float
    bucket_probs: dict[str, float]  # label -> P(YES), strictly normalized to 1.0


def calibrate_hourly_profile(
    post_timestamps_utc: Sequence[datetime],
    *,
    tracker_key: str,
    history_start_utc: datetime,
    history_end_utc: datetime,
    min_k: float = 0.6,
    max_k: float = 40.0,
) -> HourlyIntensityProfile:
    """Calibrate US Eastern `(hour, is_weekend)` hourly rates and Negative Binomial `k` from post history."""
    start = history_start_utc.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = history_end_utc.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    total_hours = max(1, int((end - start).total_seconds() // 3600))
    history_days = round(total_hours / 24.0, 2)

    # Count posts per exact UTC hour slot within [start, end)
    slot_counts = [0] * total_hours
    valid_posts = 0
    for ts in post_timestamps_utc:
        dt = ts.astimezone(timezone.utc)
        if start <= dt < end:
            idx = int((dt - start).total_seconds() // 3600)
            if 0 <= idx < total_hours:
                slot_counts[idx] += 1
                valid_posts += 1

    # Aggregate into 24h weekday & 24h weekend US Eastern bins
    wd_sum = [0.0] * 24
    wd_n = [0] * 24
    we_sum = [0.0] * 24
    we_n = [0] * 24

    for idx in range(total_hours):
        dt = start + timedelta(hours=idx)
        et = dt.astimezone(ET_TZ)
        h = et.hour
        c = float(slot_counts[idx])
        if et.weekday() >= 5:
            we_sum[h] += c
            we_n[h] += 1
        else:
            wd_sum[h] += c
            wd_n[h] += 1

    overall_rate = max(0.05, valid_posts / float(total_hours))

    # Hierarchical Empirical Bayes smoothing: shrink sparse cells gently toward hour-average and overall mean
    weekday_rates: list[float] = []
    weekend_rates: list[float] = []
    prior_h = 3.0  # pseudo-hours of smoothing per cell
    for h in range(24):
        tot_h_n = wd_n[h] + we_n[h]
        hour_pooled = ((wd_sum[h] + we_sum[h]) + 2.0 * overall_rate) / (tot_h_n + 2.0)
        wd_r = (wd_sum[h] + prior_h * hour_pooled) / (wd_n[h] + prior_h)
        we_r = (we_sum[h] + prior_h * hour_pooled) / (we_n[h] + prior_h)
        weekday_rates.append(round(max(0.02, wd_r), 5))
        weekend_rates.append(round(max(0.02, we_r), 5))

    # Estimate Negative Binomial dispersion k on full 24h daily blocks (captures bursty days & autocorrelation)
    n_days = total_hours // 24
    daily_k = 4.0
    if n_days >= 5:
        day_totals = [float(sum(slot_counts[d * 24 : (d + 1) * 24])) for d in range(n_days)]
        mean_d = sum(day_totals) / float(n_days)
        if mean_d > 0.5:
            var_d = sum((x - mean_d) ** 2 for x in day_totals) / float(n_days - 1)
            excess_var = var_d - mean_d
            if excess_var > 1e-4:
                est_k = (mean_d * mean_d) / excess_var
                daily_k = max(min_k, min(max_k, est_k))
            else:
                daily_k = max_k

    return HourlyIntensityProfile(
        tracker_key=tracker_key,
        weekday_rates=weekday_rates,
        weekend_rates=weekend_rates,
        overall_hourly_rate=round(overall_rate, 5),
        daily_dispersion_k=round(daily_k, 4),
        history_days=history_days,
        sample_posts=valid_posts,
    )


def negbin_log_pmf(n: int, *, mean: float, k: float) -> float:
    """Exact log PMF of Negative Binomial(mean=mu, size=k): Var = mu + mu^2 / k."""
    if n < 0:
        return -math.inf
    if mean <= 1e-9:
        return 0.0 if n == 0 else -math.inf
    r = max(1e-4, k)
    p = r / (r + mean)
    return (
        math.lgamma(n + r)
        - math.lgamma(r)
        - math.lgamma(n + 1)
        + r * math.log(max(1e-15, p))
        + n * math.log(max(1e-15, 1.0 - p))
    )


def poisson_log_pmf(n: int, *, mean: float) -> float:
    """Exact log PMF of Poisson(mean=mu) (reference baseline for calibration comparison)."""
    if n < 0:
        return -math.inf
    if mean <= 1e-9:
        return 0.0 if n == 0 else -math.inf
    return n * math.log(mean) - mean - math.lgamma(n + 1)


def compute_negbin_bucket_probabilities(
    *,
    current_count: int,
    rem_mean: float,
    rem_k: float,
    buckets: Sequence[CountBucketBounds],
    use_naive_poisson: bool = False,
) -> dict[str, float]:
    """Compute exact normalized bucket probabilities `P(L <= N_now + dN <= U)` for every bucket.

    Guarantees:
    - Dead deterministic buckets (`current_count > upper`) strictly get `0.0`!
    - Open upper tail `[L, +inf)` captures exact residual tail probability `1 - CDF(L - N_now - 1)`.
    - Probabilities sum strictly to `1.0`.
    """
    n_now = max(0, int(current_count))
    mu = max(0.0, float(rem_mean))
    k = max(0.1, float(rem_k))

    # Determine max finite upper bound needed for exact PMF evaluation
    max_upper = 0
    for b in buckets:
        if b.upper is not None:
            max_upper = max(max_upper, b.upper)
        max_upper = max(max_upper, b.lower)

    std = math.sqrt(mu + (0.0 if use_naive_poisson else (mu * mu / k)))
    max_dn = max(0, max_upper - n_now) + max(40, int(math.ceil(mu + 8.0 * std)))
    max_dn = min(max_dn, 15000)

    # Precompute PMF array for dN = 0..max_dn
    pmf: list[float] = []
    if mu <= 1e-9:
        pmf = [1.0]
    else:
        for dn in range(max_dn + 1):
            lp = poisson_log_pmf(dn, mean=mu) if use_naive_poisson else negbin_log_pmf(dn, mean=mu, k=k)
            pmf.append(math.exp(lp) if lp > -700.0 else 0.0)

    raw_probs: dict[str, float] = {}
    for b in buckets:
        # Strictly dead bucket: current_count already exceeded upper bound
        if b.upper is not None and n_now > b.upper:
            raw_probs[b.label] = 0.0
            continue

        dn_lo = max(0, b.lower - n_now)
        if b.upper is None:
            # Open upper tail [lower, +inf) = 1.0 - P(dN < dn_lo)
            cdf_below = sum(pmf[: min(dn_lo, len(pmf))])
            p_val = max(0.0, 1.0 - cdf_below)
        else:
            dn_hi = max(0, b.upper - n_now)
            if dn_lo >= len(pmf):
                p_val = 0.0
            else:
                p_val = sum(pmf[dn_lo : min(dn_hi + 1, len(pmf))])
        raw_probs[b.label] = max(0.0, p_val)

    # Normalize strictly to 1.0 across live buckets (preserving strict 0.0 on dead buckets)
    total_p = sum(raw_probs.values())
    if total_p <= 1e-12:
        # Edge case: current_count exceeds every finite bucket -> assign 1.0 to highest open/last bucket
        live_labels = [b.label for b in buckets if b.upper is None or n_now <= b.upper]
        if live_labels:
            for lbl in raw_probs:
                raw_probs[lbl] = 1.0 / len(live_labels) if lbl in live_labels else 0.0
        return raw_probs

    return {lbl: (p / total_p if p > 0.0 else 0.0) for lbl, p in raw_probs.items()}


def forecast_window(
    *,
    profile: HourlyIntensityProfile,
    current_count: int,
    window_start_utc: datetime,
    window_end_utc: datetime,
    now_utc: datetime,
    buckets: Sequence[CountBucketBounds],
    use_naive_poisson: bool = False,
) -> WindowForecast:
    """Forecast final count `N_total = N_now + dN_rem` using ET hourly profile + NegBin + Bayesian shrinkage."""
    start = window_start_utc.astimezone(timezone.utc)
    end = window_end_utc.astimezone(timezone.utc)
    now = now_utc.astimezone(timezone.utc)

    total_hours = max(1e-6, (end - start).total_seconds() / 3600.0)
    hours_elapsed = max(0.0, min(total_hours, (now - start).total_seconds() / 3600.0))
    hours_remaining = max(0.0, (end - now).total_seconds() / 3600.0)

    exp_elapsed = profile.expected_count_between(start, min(now, end))
    exp_rem = profile.expected_count_between(max(now, start), end)

    # Adaptive Bayesian shrinkage of observed current-window pace toward historical rate 1.0
    # Weight grows with elapsed fraction AND expected elapsed volume (guards against overfitting in early hours)
    frac_elapsed = hours_elapsed / total_hours
    prior_strength = max(40.0, profile.overall_hourly_rate * 72.0)  # ~3 days prior pseudo-count
    base_weight = exp_elapsed / (exp_elapsed + prior_strength) if exp_elapsed > 0.0 else 0.0
    shrinkage_weight = min(0.80, base_weight * (0.35 + 0.65 * frac_elapsed))

    if exp_elapsed >= 1.0 and hours_elapsed > 0.0:
        obs_mult = current_count / exp_elapsed
        obs_mult_clamped = max(0.25, min(3.0, obs_mult))
    else:
        obs_mult_clamped = 1.0
        shrinkage_weight = 0.0

    pace_mult = (1.0 - shrinkage_weight) * 1.0 + shrinkage_weight * obs_mult_clamped
    rem_mean = max(0.0, pace_mult * exp_rem)

    # Scale Negative Binomial dispersion k smoothly with remaining horizon (partial multi-day persistence alpha=0.65)
    rem_days = max(0.25, hours_remaining / 24.0)
    eff_k = max(0.5, min(50.0, profile.daily_dispersion_k * (rem_days ** 0.65)))

    rem_var = rem_mean if use_naive_poisson else (rem_mean + (rem_mean * rem_mean / eff_k))
    rem_std = math.sqrt(max(0.0, rem_var))

    probs = compute_negbin_bucket_probabilities(
        current_count=current_count,
        rem_mean=rem_mean,
        rem_k=eff_k,
        buckets=buckets,
        use_naive_poisson=use_naive_poisson,
    )

    return WindowForecast(
        current_count=int(current_count),
        hours_elapsed=round(hours_elapsed, 3),
        hours_remaining=round(hours_remaining, 3),
        expected_elapsed_profile=round(exp_elapsed, 2),
        expected_remaining_profile=round(exp_rem, 2),
        pace_multiplier=round(pace_mult, 4),
        shrinkage_weight=round(shrinkage_weight, 4),
        remaining_mean=round(rem_mean, 2),
        remaining_std=round(rem_std, 2),
        dispersion_k=round(eff_k, 4),
        proj_mean=round(current_count + rem_mean, 2),
        proj_std=round(rem_std, 2),
        bucket_probs=probs,
    )


def evaluate_brier_calibration(
    post_timestamps_utc: Sequence[datetime],
    *,
    tracker_key: str,
    window_hours: int = 168,
    bucket_width: int = 20,
    eval_fractions: Sequence[float] = (0.25, 0.50, 0.75),
) -> dict[str, float | int]:
    """Walk-forward Brier score sanity-check comparing Negative Binomial+ET profile vs naive constant Poisson."""
    if not post_timestamps_utc:
        return {"windows_evaluated": 0, "brier_negbin": 0.0, "brier_naive_poisson": 0.0}

    sorted_ts = sorted(ts.astimezone(timezone.utc) for ts in post_timestamps_utc)
    t_min = sorted_ts[0].replace(minute=0, second=0, microsecond=0)
    t_max = sorted_ts[-1].replace(minute=0, second=0, microsecond=0)
    span_hours = int((t_max - t_min).total_seconds() // 3600)
    # Need at least 14 days history + 1 window
    min_train_h = 14 * 24
    if span_hours < min_train_h + window_hours:
        return {"windows_evaluated": 0, "brier_negbin": 0.0, "brier_naive_poisson": 0.0}

    # Construct standard 20-wide buckets covering 0..600+
    buckets: list[CountBucketBounds] = [CountBucketBounds(f"<{bucket_width}", 0, bucket_width - 1)]
    for lo in range(bucket_width, 580, bucket_width):
        buckets.append(CountBucketBounds(f"{lo}-{lo + bucket_width - 1}", lo, lo + bucket_width - 1))
    buckets.append(CountBucketBounds("580+", 580, None))

    brier_nb_sum = 0.0
    brier_pois_sum = 0.0
    n_evals = 0

    step_h = 24  # rolling daily start windows
    for offset_h in range(min_train_h, span_hours - window_hours + 1, step_h):
        w_start = t_min + timedelta(hours=offset_h)
        w_end = w_start + timedelta(hours=window_hours)
        train_start = max(t_min, w_start - timedelta(days=30))
        profile = calibrate_hourly_profile(
            sorted_ts,
            tracker_key=tracker_key,
            history_start_utc=train_start,
            history_end_utc=w_start,
        )
        # Actual total count in [w_start, w_end)
        actual_total = sum(1 for ts in sorted_ts if w_start <= ts < w_end)
        winner_lbl = next(
            b.label for b in buckets if actual_total >= b.lower and (b.upper is None or actual_total <= b.upper)
        )

        # Flat-rate profile for naive Poisson baseline
        flat_profile = HourlyIntensityProfile(
            tracker_key=tracker_key,
            weekday_rates=[profile.overall_hourly_rate] * 24,
            weekend_rates=[profile.overall_hourly_rate] * 24,
            overall_hourly_rate=profile.overall_hourly_rate,
            daily_dispersion_k=50.0,
        )

        for frac in eval_fractions:
            t_now = w_start + timedelta(hours=window_hours * frac)
            n_now = sum(1 for ts in sorted_ts if w_start <= ts < t_now)

            fc_nb = forecast_window(
                profile=profile,
                current_count=n_now,
                window_start_utc=w_start,
                window_end_utc=w_end,
                now_utc=t_now,
                buckets=buckets,
                use_naive_poisson=False,
            )
            fc_pois = forecast_window(
                profile=flat_profile,
                current_count=n_now,
                window_start_utc=w_start,
                window_end_utc=w_end,
                now_utc=t_now,
                buckets=buckets,
                use_naive_poisson=True,
            )

            # Multi-class Brier score: sum_i (p_i - y_i)^2
            bs_nb = sum((fc_nb.bucket_probs[b.label] - (1.0 if b.label == winner_lbl else 0.0)) ** 2 for b in buckets)
            bs_p = sum((fc_pois.bucket_probs[b.label] - (1.0 if b.label == winner_lbl else 0.0)) ** 2 for b in buckets)
            brier_nb_sum += bs_nb
            brier_pois_sum += bs_p
            n_evals += 1

    return {
        "windows_evaluated": n_evals,
        "brier_negbin": round(brier_nb_sum / max(1, n_evals), 5),
        "brier_naive_poisson": round(brier_pois_sum / max(1, n_evals), 5),
    }
