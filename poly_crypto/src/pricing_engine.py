from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import median
from typing import Sequence

from .market_parser import MarketType, ParsedCryptoMarket

SECONDS_PER_YEAR = 365.0 * 86400.0
_SQRT_2 = math.sqrt(2.0)
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_PROB_MIN = 0.001
_PROB_MAX = 0.999


@dataclass(frozen=True, slots=True)
class OptionQuote:
    expiry_utc: datetime
    strike: float
    mark_iv: float  # Decimal annualized IV (e.g. 0.62 for 62%)
    underlying_price: float  # Forward price for this expiry
    option_type: str = "C"  # "C" | "P"
    open_interest: float = 0.0
    bid_price: float | None = None
    ask_price: float | None = None


@dataclass(frozen=True, slots=True)
class ExpirySlice:
    expiry_utc: datetime
    t_years: float
    forward: float
    strikes: tuple[float, ...]
    log_moneyness: tuple[float, ...]
    ivs: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class IVPoint:
    ok: bool
    reason: str
    iv: float | None = None
    forward: float | None = None
    t_years: float = 0.0


@dataclass(frozen=True, slots=True)
class PricingResult:
    ok: bool
    skip_action: str | None
    reason: str
    prob_yes: float | None = None
    prob_no: float | None = None
    iv_used: float | None = None
    forward_used: float | None = None
    t_years: float = 0.0
    d_sigma_dk: float | None = None
    atm_iv_used: float | None = None
    barrier_iv_raw: float | None = None
    rv_7d_used: float | None = None
    forward_raw: float | None = None
    basis_ratio: float = 1.0


def norm_cdf(x: float) -> float:
    """Standard normal CDF N(x) computed via math.erf."""
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def norm_pdf(x: float) -> float:
    """Standard normal PDF phi(x) = exp(-x^2 / 2) / sqrt(2*pi)."""
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def _log_norm_cdf_neg(x: float) -> float:
    """Compute ln(N(x)) safely for very negative x without underflow.

    For x >= -8.0, math.erfc(-x / sqrt(2)) / 2 is accurate in IEEE 754 float64.
    For x < -8.0, use Mills ratio asymptotic expansion for N(-z) with z = -x > 8:
      N(-z) = exp(-z^2/2) / (z * sqrt(2*pi)) * (1 - 1/z^2 + 3/z^4 - 15/z^6)
    """
    if x >= -8.0:
        val = 0.5 * math.erfc(-x / _SQRT_2)
        return math.log(max(val, 1e-300))
    z = -x
    inv_z2 = 1.0 / (z * z)
    series = 1.0 - inv_z2 + 3.0 * (inv_z2 ** 2) - 15.0 * (inv_z2 ** 3)
    return -0.5 * z * z - math.log(z * _SQRT_2PI) + math.log(max(series, 1e-12))


def _safe_ratio_times_norm_cdf(ratio: float, x: float) -> float:
    """Compute ratio * N(x) in log-space to prevent overflow when ratio >> 1 and x << 0."""
    if ratio <= 0.0:
        return 0.0
    if x >= -8.0:
        val = ratio * (0.5 * math.erfc(-x / _SQRT_2))
        return min(val, 1.0)
    log_val = math.log(ratio) + _log_norm_cdf_neg(x)
    if log_val < -700.0:
        return 0.0
    if log_val >= 0.0:
        return 1.0
    return math.exp(log_val)


def clamp_prob(p: float) -> float:
    if not math.isfinite(p):
        return 0.5
    return max(_PROB_MIN, min(_PROB_MAX, p))


def calc_d2(forward: float, strike: float, t_years: float, sigma: float) -> float:
    mu = -0.5 * sigma * sigma
    s = sigma * math.sqrt(t_years)
    return (math.log(forward / strike) + mu * t_years) / s


def prob_expiry_above(
    forward: float,
    strike: float,
    t_years: float,
    sigma: float,
    d_sigma_dk: float = 0.0,
) -> float:
    """P(S_T >= K) = N(d2(K)) - Vega(K) * (d_sigma/dK) under Breeden-Litzenberger smile calibration."""
    if forward <= 0.0 or strike <= 0.0 or t_years <= 0.0 or sigma <= 0.0:
        raise ValueError("Invalid parameters for prob_expiry_above")
    d2 = calc_d2(forward, strike, t_years, sigma)
    vega_k = strike * math.sqrt(t_years) * norm_pdf(d2)
    return clamp_prob(norm_cdf(d2) - vega_k * float(d_sigma_dk))


def prob_expiry_below(
    forward: float,
    strike: float,
    t_years: float,
    sigma: float,
    d_sigma_dk: float = 0.0,
) -> float:
    """P(S_T <= K) = 1 - P(S_T >= K) = N(-d2(K)) + Vega(K) * (d_sigma/dK)."""
    if forward <= 0.0 or strike <= 0.0 or t_years <= 0.0 or sigma <= 0.0:
        raise ValueError("Invalid parameters for prob_expiry_below")
    d2 = calc_d2(forward, strike, t_years, sigma)
    vega_k = strike * math.sqrt(t_years) * norm_pdf(d2)
    return clamp_prob(norm_cdf(-d2) + vega_k * float(d_sigma_dk))


def prob_expiry_range(
    forward: float,
    strike_low: float,
    strike_high: float,
    t_years: float,
    sigma_low: float,
    sigma_high: float | None = None,
    d_sigma_dk_low: float = 0.0,
    d_sigma_dk_high: float = 0.0,
) -> float:
    """P(K1 <= S_T <= K2) = max(0, P_smile(S_T >= K1) - P_smile(S_T >= K2))."""
    if (
        forward <= 0.0
        or strike_low <= 0.0
        or strike_high <= strike_low
        or t_years <= 0.0
        or sigma_low <= 0.0
    ):
        raise ValueError("Invalid parameters for prob_expiry_range")
    sig_hi = sigma_low if sigma_high is None else sigma_high
    if sig_hi <= 0.0:
        raise ValueError("Invalid sigma_high for prob_expiry_range")
    d2_lo = calc_d2(forward, strike_low, t_years, sigma_low)
    vega_lo = strike_low * math.sqrt(t_years) * norm_pdf(d2_lo)
    p1 = max(0.0, min(1.0, norm_cdf(d2_lo) - vega_lo * float(d_sigma_dk_low)))

    d2_hi = calc_d2(forward, strike_high, t_years, sig_hi)
    vega_hi = strike_high * math.sqrt(t_years) * norm_pdf(d2_hi)
    p2 = max(0.0, min(1.0, norm_cdf(d2_hi) - vega_hi * float(d_sigma_dk_high)))
    return clamp_prob(max(0.0, p1 - p2))


def prob_one_touch_up(forward: float, barrier_high: float, t_years: float, sigma: float) -> float:
    """P(max_{0<=t<=T} S_t >= H) for H > F using exact reflection principle under forward measure."""
    if forward <= 0.0 or barrier_high <= 0.0 or t_years <= 0.0 or sigma <= 0.0:
        raise ValueError("Invalid parameters for prob_one_touch_up")
    if barrier_high <= forward:
        return _PROB_MAX

    mu = -0.5 * sigma * sigma
    s = sigma * math.sqrt(t_years)
    ln_h_f = math.log(barrier_high / forward)
    z1 = (-ln_h_f + mu * t_years) / s
    z2 = (-ln_h_f - mu * t_years) / s
    term1 = norm_cdf(z1)
    term2 = _safe_ratio_times_norm_cdf(forward / barrier_high, z2)
    return clamp_prob(term1 + term2)


def prob_one_touch_down(forward: float, barrier_low: float, t_years: float, sigma: float) -> float:
    """P(min_{0<=t<=T} S_t <= L) for L < F using overflow-safe reflection principle."""
    if forward <= 0.0 or barrier_low <= 0.0 or t_years <= 0.0 or sigma <= 0.0:
        raise ValueError("Invalid parameters for prob_one_touch_down")
    if barrier_low >= forward:
        return _PROB_MAX

    mu = -0.5 * sigma * sigma
    s = sigma * math.sqrt(t_years)
    ln_l_f = math.log(barrier_low / forward)  # strictly negative
    z1 = (ln_l_f - mu * t_years) / s
    z2 = (ln_l_f + mu * t_years) / s
    term1 = norm_cdf(z1)
    term2 = _safe_ratio_times_norm_cdf(forward / barrier_low, z2)
    return clamp_prob(term1 + term2)


class IVSurface:
    """Deribit implied volatility surface supporting log-moneyness smile & total-variance time interpolation."""

    def __init__(
        self,
        *,
        asset: str,
        spot_price: float,
        slices: Sequence[ExpirySlice],
        now_utc: datetime,
    ) -> None:
        self.asset = asset.upper()
        self.spot_price = float(spot_price)
        self.slices = tuple(sorted(slices, key=lambda s: s.t_years))
        self.now_utc = now_utc

    @classmethod
    def from_quotes(
        cls,
        *,
        asset: str,
        spot_price: float,
        quotes: Sequence[OptionQuote],
        now_utc: datetime | None = None,
    ) -> IVSurface:
        ref = now_utc or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)

        by_expiry: dict[datetime, list[OptionQuote]] = {}
        for q in quotes:
            exp = q.expiry_utc
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= ref:
                continue
            if q.mark_iv <= 0.0 or q.underlying_price <= 0.0 or q.strike <= 0.0:
                continue
            by_expiry.setdefault(exp, []).append(q)

        slices: list[ExpirySlice] = []
        for exp_dt, group in sorted(by_expiry.items(), key=lambda x: x[0]):
            t_years = (exp_dt - ref).total_seconds() / SECONDS_PER_YEAR
            if t_years <= 0.0:
                continue
            forward = float(median(q.underlying_price for q in group))
            if forward <= 0.0:
                continue

            # Deduplicate C/P quotes per strike (average valid mark_iv at same strike)
            by_strike: dict[float, list[float]] = {}
            for q in group:
                by_strike.setdefault(float(q.strike), []).append(float(q.mark_iv))

            sorted_strikes = sorted(by_strike.keys())
            if not sorted_strikes:
                continue

            strikes_t = tuple(sorted_strikes)
            log_m_t = tuple(math.log(k / forward) for k in sorted_strikes)
            ivs_t = tuple(sum(by_strike[k]) / len(by_strike[k]) for k in sorted_strikes)

            slices.append(
                ExpirySlice(
                    expiry_utc=exp_dt,
                    t_years=t_years,
                    forward=forward,
                    strikes=strikes_t,
                    log_moneyness=log_m_t,
                    ivs=ivs_t,
                )
            )

        return cls(asset=asset, spot_price=spot_price, slices=slices, now_utc=ref)

    @staticmethod
    def _interpolate_smile(slc: ExpirySlice, strike: float) -> float:
        m = math.log(strike / slc.forward)
        lm = slc.log_moneyness
        ivs = slc.ivs
        if len(lm) == 1 or m <= lm[0]:
            return ivs[0]
        if m >= lm[-1]:
            return ivs[-1]
        idx = bisect.bisect_right(lm, m) - 1
        idx = max(0, min(idx, len(lm) - 2))
        m0, m1 = lm[idx], lm[idx + 1]
        if m1 <= m0 + 1e-12:
            return ivs[idx]
        w = (m - m0) / (m1 - m0)
        return ivs[idx] + w * (ivs[idx + 1] - ivs[idx])

    def interpolate(
        self,
        *,
        strike: float,
        t_years: float,
        min_iv: float = 0.15,
        max_iv: float = 2.50,
        max_front_expiry_fallback_days: float = 7.0,
    ) -> IVPoint:
        """Interpolate IV (smile in ln(K/F) + total variance w=sigma^2*T in time) and forward F(T)."""
        if not self.slices:
            return IVPoint(False, "no_option_slices", t_years=t_years)
        if strike <= 0.0 or t_years <= 0.0:
            return IVPoint(False, "invalid_strike_or_time", t_years=t_years)

        first = self.slices[0]
        last = self.slices[-1]

        if t_years > last.t_years + 1e-9:
            return IVPoint(
                False,
                f"target_T={t_years*365:.1f}d > max_deribit_T={last.t_years*365:.1f}d",
                t_years=t_years,
            )

        if t_years <= first.t_years:
            front_days = first.t_years * 365.0
            if front_days > max_front_expiry_fallback_days:
                return IVPoint(
                    False,
                    f"nearest_expiry_too_far ({front_days:.1f}d > {max_front_expiry_fallback_days:g}d)",
                    t_years=t_years,
                )
            iv = self._interpolate_smile(first, strike)
            # Interpolate forward cleanly between spot (t=0) and first expiry (t=T0)
            frac = max(0.0, min(1.0, t_years / first.t_years)) if first.t_years > 0 else 1.0
            fwd = self.spot_price + (first.forward - self.spot_price) * frac if self.spot_price > 0 else first.forward
        else:
            # Find adjacent slices T1 <= T <= T2
            t_list = [s.t_years for s in self.slices]
            idx = bisect.bisect_right(t_list, t_years) - 1
            idx = max(0, min(idx, len(self.slices) - 2))
            s1 = self.slices[idx]
            s2 = self.slices[idx + 1]

            iv1 = self._interpolate_smile(s1, strike)
            iv2 = self._interpolate_smile(s2, strike)

            dt = s2.t_years - s1.t_years
            alpha = (t_years - s1.t_years) / dt if dt > 1e-12 else 0.0
            alpha = max(0.0, min(1.0, alpha))

            w1 = (iv1 * iv1) * s1.t_years
            w2 = (iv2 * iv2) * s2.t_years
            w_t = w1 + alpha * (w2 - w1)
            if w_t <= 0.0:
                return IVPoint(False, "non_positive_total_variance", t_years=t_years)
            iv = math.sqrt(w_t / t_years)
            fwd = s1.forward + alpha * (s2.forward - s1.forward)

        if not math.isfinite(iv) or iv < min_iv or iv > max_iv:
            return IVPoint(
                False,
                f"iv_out_of_bounds ({iv:.4f} not in [{min_iv:.2f}, {max_iv:.2f}])",
                iv=iv,
                forward=fwd,
                t_years=t_years,
            )
        if not math.isfinite(fwd) or fwd <= 0.0:
            return IVPoint(False, "invalid_forward", iv=iv, t_years=t_years)

        return IVPoint(True, "ok", iv=iv, forward=fwd, t_years=t_years)

    def interpolate_slope(
        self,
        *,
        strike: float,
        t_years: float,
        rel_step: float = 0.01,
        max_front_expiry_fallback_days: float = 7.0,
    ) -> float:
        """Compute local volatility smile slope d(sigma)/dK via symmetric finite difference."""
        if strike <= 0.0 or t_years <= 0.0 or not self.slices:
            return 0.0
        dk = max(strike * rel_step, 1e-6)
        k_lo = max(1e-6, strike - dk)
        k_hi = strike + dk
        pt_lo = self.interpolate(
            strike=k_lo,
            t_years=t_years,
            min_iv=0.01,
            max_iv=5.0,
            max_front_expiry_fallback_days=max_front_expiry_fallback_days,
        )
        pt_hi = self.interpolate(
            strike=k_hi,
            t_years=t_years,
            min_iv=0.01,
            max_iv=5.0,
            max_front_expiry_fallback_days=max_front_expiry_fallback_days,
        )
        if not pt_lo.ok or not pt_hi.ok or pt_lo.iv is None or pt_hi.iv is None:
            return 0.0
        return (pt_hi.iv - pt_lo.iv) / (k_hi - k_lo)

    def get_atm_iv(self, days: float = 7.0) -> float | None:
        """Return reference ATM IV at `days` horizon (for dashboard telemetry)."""
        if self.spot_price <= 0.0 or not self.slices:
            return None
        target_t = min(days / 365.0, self.slices[-1].t_years)
        pt = self.interpolate(
            strike=self.spot_price,
            t_years=max(target_t, self.slices[0].t_years),
            min_iv=0.05,
            max_iv=4.0,
            max_front_expiry_fallback_days=30.0,
        )
        return pt.iv if pt.ok else None


def calc_effective_sigma(
    iv_atm: float,
    rv_7d: float | None = None,
    *,
    rv_cap_multiplier: float = 1.15,
    min_iv: float = 0.15,
    max_iv: float = 2.50,
) -> float:
    """Compute put-skew-free volatility: `sigma = min(IV_ATM, 1.15 * RV_7d)`, falling back to `IV_ATM` if RV is unavailable."""
    base = float(iv_atm)
    if rv_7d is not None and math.isfinite(float(rv_7d)) and float(rv_7d) > 0.0 and rv_cap_multiplier > 0.0:
        sigma = min(base, float(rv_cap_multiplier) * float(rv_7d))
    else:
        sigma = base
    return max(float(min_iv), min(float(max_iv), sigma))


def price_parsed_market(
    parsed: ParsedCryptoMarket,
    surface: IVSurface,
    *,
    now_utc: datetime | None = None,
    min_iv: float = 0.15,
    max_iv: float = 2.50,
    max_front_expiry_fallback_days: float = 7.0,
    one_touch_atm_iv_weight: float = 0.50,  # kept for signature compatibility; superseded by min(IV_ATM, 1.15*RV_7d)
    rv_7d: float | None = None,
    rv_cap_multiplier: float = 1.15,
    binance_spot: float | None = None,
    deribit_spot: float | None = None,
    max_feed_divergence_pct: float = 0.005,
) -> PricingResult:
    """Compute put-skew-free YES and NO probabilities for a parsed Polymarket crypto market.

    - Uses `sigma = min(IV_ATM, rv_cap_multiplier * RV_7d)` (default `1.15 * RV_7d`) for both
      ONE_TOUCH and EXPIRY markets, eliminating Deribit put-skew wing inflation (audit #4).
      Falls back cleanly to `IV_ATM` only when `rv_7d` is unavailable.
    - Adjusts Deribit forward to Binance spot settlement basis (`F *= binance_spot / deribit_spot`)
      guarded by `max_feed_divergence_pct` (P2-6).
    """
    _ = one_touch_atm_iv_weight
    ref = now_utc or surface.now_utc
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    t_years = (parsed.end_date_utc - ref).total_seconds() / SECONDS_PER_YEAR
    if t_years <= 0.0:
        return PricingResult(False, "SKIP_SHORT_TERM", "non_positive_t_years", t_years=t_years)

    # Guard & compute Binance/Deribit spot basis ratio (P2-6)
    basis_ratio = 1.0
    if binance_spot is not None and deribit_spot is not None:
        if binance_spot <= 0.0 or deribit_spot <= 0.0:
            return PricingResult(False, "SKIP_FEED_DIVERGENCE", "invalid_spot_for_basis", t_years=t_years)
        div = abs(float(deribit_spot) - float(binance_spot)) / float(binance_spot)
        if max_feed_divergence_pct > 0.0 and div > max_feed_divergence_pct + 1e-12:
            return PricingResult(
                False,
                "SKIP_FEED_DIVERGENCE",
                f"feed_divergence={div*100:.3f}% > {max_feed_divergence_pct*100:.2f}% "
                f"(deribit={deribit_spot:.2f}, binance={binance_spot:.2f})",
                t_years=t_years,
            )
        basis_ratio = float(binance_spot) / float(deribit_spot)

    # Resolve Deribit forward F_raw(T) and ATM IV at K = F_raw(T)
    ref_strike = surface.spot_price if surface.spot_price > 0.0 else parsed.strike_low
    fwd_probe = surface.interpolate(
        strike=ref_strike,
        t_years=t_years,
        min_iv=min_iv,
        max_iv=max_iv,
        max_front_expiry_fallback_days=max_front_expiry_fallback_days,
    )
    if not fwd_probe.ok or fwd_probe.forward is None:
        return PricingResult(False, "SKIP_IV_UNAVAILABLE", fwd_probe.reason, t_years=t_years)

    fwd_raw = fwd_probe.forward
    atm_pt = surface.interpolate(
        strike=fwd_raw,
        t_years=t_years,
        min_iv=min_iv,
        max_iv=max_iv,
        max_front_expiry_fallback_days=max_front_expiry_fallback_days,
    )
    if not atm_pt.ok or atm_pt.iv is None:
        return PricingResult(False, "SKIP_IV_UNAVAILABLE", f"atm_iv:{atm_pt.reason}", t_years=t_years)

    atm_iv_used = float(atm_pt.iv)
    rv_clean = float(rv_7d) if (rv_7d is not None and math.isfinite(float(rv_7d)) and float(rv_7d) > 0.0) else None
    sigma = calc_effective_sigma(
        atm_iv_used,
        rv_7d=rv_clean,
        rv_cap_multiplier=rv_cap_multiplier,
        min_iv=min_iv,
        max_iv=max_iv,
    )
    fwd = fwd_raw * basis_ratio

    # Optional diagnostic: capture raw strike IV without letting put-skew inflate pricing
    strike_pt = surface.interpolate(
        strike=parsed.strike_low,
        t_years=t_years,
        min_iv=0.01,
        max_iv=5.0,
        max_front_expiry_fallback_days=max_front_expiry_fallback_days,
    )
    barrier_iv_raw: float | None = float(strike_pt.iv) if (strike_pt.ok and strike_pt.iv is not None) else None

    if parsed.market_type == MarketType.EXPIRY_RANGE:
        assert parsed.strike_high is not None
        prob_yes = prob_expiry_range(
            fwd,
            parsed.strike_low,
            parsed.strike_high,
            t_years,
            sigma,
            sigma,
            d_sigma_dk_low=0.0,
            d_sigma_dk_high=0.0,
        )
    elif parsed.market_type == MarketType.EXPIRY_ABOVE:
        prob_yes = prob_expiry_above(fwd, parsed.strike_low, t_years, sigma, d_sigma_dk=0.0)
    elif parsed.market_type == MarketType.EXPIRY_BELOW:
        prob_yes = prob_expiry_below(fwd, parsed.strike_low, t_years, sigma, d_sigma_dk=0.0)
    elif parsed.market_type == MarketType.ONE_TOUCH_UP:
        prob_yes = prob_one_touch_up(fwd, parsed.strike_low, t_years, sigma)
    elif parsed.market_type == MarketType.ONE_TOUCH_DOWN:
        prob_yes = prob_one_touch_down(fwd, parsed.strike_low, t_years, sigma)
    else:
        return PricingResult(False, "SKIP_PARSE", f"unsupported_type:{parsed.market_type}", t_years=t_years)

    prob_no = clamp_prob(1.0 - prob_yes)
    return PricingResult(
        ok=True,
        skip_action=None,
        reason="ok",
        prob_yes=prob_yes,
        prob_no=prob_no,
        iv_used=sigma,
        forward_used=fwd,
        t_years=t_years,
        d_sigma_dk=0.0,
        atm_iv_used=atm_iv_used,
        barrier_iv_raw=barrier_iv_raw,
        rv_7d_used=rv_clean,
        forward_raw=fwd_raw,
        basis_ratio=basis_ratio,
    )
