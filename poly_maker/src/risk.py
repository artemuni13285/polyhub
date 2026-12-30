"""Risk shields for sim_poly_maker: Volatility Circuit Breaker, Macro Calendar Stop, Skew Cap & Kill-Switch."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

from .config import MacroCalendarEvent, RiskConfig


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(slots=True)
class CircuitBreakerCheck:
    triggered: bool
    jump_usd: float
    cooldown_until: datetime | None = None
    reason: str = ""


@dataclass(slots=True)
class CalendarStopCheck:
    active: bool
    event_name: str = ""
    reason: str = ""


@dataclass(slots=True)
class KillSwitchCheck:
    tripped: bool
    reason: str = ""
    daily_loss_pct: float = 0.0
    drawdown_pct: float = 0.0


class VolatilityCircuitBreaker:
    """Per-market rolling 60s midpoint jump guard (|Δmid| >= 2.0¢ -> 30-min COOLDOWN with $0 rewards)."""

    def __init__(
        self,
        *,
        window_seconds: int = 60,
        jump_threshold_usd: float = 0.020,
        cooldown_minutes: int = 30,
    ) -> None:
        self.window_seconds = max(5, int(window_seconds))
        self.jump_threshold_usd = float(jump_threshold_usd)
        self.cooldown_minutes = max(1, int(cooldown_minutes))
        self._history: dict[str, deque[tuple[float, float]]] = {}
        self._cooldown_until: dict[str, datetime] = {}

    def restore_cooldown(self, condition_id: str, cooldown_until_iso: str | None) -> None:
        dt = parse_iso_utc(cooldown_until_iso)
        if dt is not None:
            self._cooldown_until[condition_id] = dt

    def get_cooldown_until(self, condition_id: str, now_utc: datetime) -> datetime | None:
        until = self._cooldown_until.get(condition_id)
        if until is None:
            return None
        if now_utc >= until:
            self._cooldown_until.pop(condition_id, None)
            return None
        return until

    def is_in_cooldown(self, condition_id: str, now_utc: datetime) -> bool:
        return self.get_cooldown_until(condition_id, now_utc) is not None

    def observe_midpoint(
        self,
        condition_id: str,
        midpoint: float,
        now_utc: datetime,
    ) -> CircuitBreakerCheck:
        """Record midpoint observation and trigger 30m cooldown if 60s range >= threshold.

        Once a market is already in active COOLDOWN, suppress repeated CB triggers on the
        same WS sweep burst until cooldown expires (prevents re-firing 6-19ms after hist.clear()).
        """
        if midpoint <= 0.0 or midpoint >= 1.0:
            return CircuitBreakerCheck(triggered=False, jump_usd=0.0)

        active_cd = self.get_cooldown_until(condition_id, now_utc)
        if active_cd is not None:
            # Market is already cooling down: keep rolling buffer clean and never re-trigger CB
            self._history.pop(condition_id, None)
            return CircuitBreakerCheck(
                triggered=False,
                jump_usd=0.0,
                cooldown_until=active_cd,
                reason="IN_COOLDOWN",
            )

        now_ts = now_utc.timestamp()
        hist = self._history.setdefault(condition_id, deque())
        cutoff = now_ts - float(self.window_seconds)
        while hist and hist[0][0] < cutoff:
            hist.popleft()
        hist.append((now_ts, midpoint))

        if len(hist) < 2:
            return CircuitBreakerCheck(triggered=False, jump_usd=0.0)

        mids = [m for _, m in hist]
        jump = round(max(mids) - min(mids), 6)
        if jump >= self.jump_threshold_usd - 1e-9:
            until = now_utc + timedelta(minutes=self.cooldown_minutes)
            self._cooldown_until[condition_id] = until
            # Clear rolling history so post-cooldown observations start on a fresh baseline
            hist.clear()
            return CircuitBreakerCheck(
                triggered=True,
                jump_usd=jump,
                cooldown_until=until,
                reason=f"CIRCUIT_BREAKER (d_mid={jump * 100:.2f}c >= {self.jump_threshold_usd * 100:.1f}c/{self.window_seconds}s)",
            )
        return CircuitBreakerCheck(triggered=False, jump_usd=jump)

    def forget_market(self, condition_id: str) -> None:
        self._history.pop(condition_id, None)
        self._cooldown_until.pop(condition_id, None)


def check_macro_calendar_stop(
    events: Iterable[MacroCalendarEvent],
    *,
    now_utc: datetime,
    before_minutes: int = 30,
    after_minutes: int = 30,
) -> CalendarStopCheck:
    """Return active=True if `now_utc` falls inside [event_ts - before, event_ts + after]."""
    ref = now_utc.astimezone(timezone.utc)
    before = timedelta(minutes=max(0, int(before_minutes)))
    after = timedelta(minutes=max(0, int(after_minutes)))
    for ev in events:
        ev_dt = parse_iso_utc(ev.ts_utc)
        if ev_dt is None:
            continue
        if (ev_dt - before) <= ref <= (ev_dt + after):
            return CalendarStopCheck(
                active=True,
                event_name=ev.name,
                reason=f"CALENDAR_STOP:{ev.name}",
            )
    return CalendarStopCheck(active=False)


def should_force_adverse_unload(
    *,
    shares: float,
    avg_entry_price: float,
    current_best_bid: float,
    loss_per_share_threshold: float = 0.05,
    circuit_breaker_triggered: bool = False,
) -> tuple[bool, str]:
    """Check whether open toxic inventory must be force-unloaded at worst current best_bid."""
    if shares <= 1e-6:
        return False, ""
    if circuit_breaker_triggered:
        return True, "circuit_breaker_with_inventory"
    if current_best_bid > 0.0 and avg_entry_price > 0.0:
        loss_per_sh = avg_entry_price - current_best_bid
        if loss_per_sh >= loss_per_share_threshold - 1e-9:
            return True, f"adverse_move (-{loss_per_sh * 100:.2f}c/sh <= -{loss_per_share_threshold * 100:.1f}c)"
    return False, ""


def evaluate_portfolio_kill_switch(
    *,
    mtm_equity_usd: float,
    daily_start_equity_usd: float,
    peak_equity_usd: float,
    consecutive_api_errors: int,
    cfg: RiskConfig,
) -> KillSwitchCheck:
    """Evaluate portfolio-level Bid-MTM Kill-Switch (-5% daily, -10% peak DD, consecutive API errors)."""
    daily_loss_pct = (
        max(0.0, (daily_start_equity_usd - mtm_equity_usd) / daily_start_equity_usd)
        if daily_start_equity_usd > 0.0
        else 0.0
    )
    dd_pct = (
        max(0.0, (peak_equity_usd - mtm_equity_usd) / peak_equity_usd)
        if peak_equity_usd > 0.0
        else 0.0
    )

    ks = cfg.kill_switch
    if daily_loss_pct >= ks.max_daily_loss_pct - 1e-9:
        return KillSwitchCheck(
            tripped=True,
            reason=f"KILL_SWITCH_DAILY_LOSS ({daily_loss_pct * 100:.2f}% >= {ks.max_daily_loss_pct * 100:.1f}%)",
            daily_loss_pct=round(daily_loss_pct * 100.0, 2),
            drawdown_pct=round(dd_pct * 100.0, 2),
        )
    if dd_pct >= ks.max_drawdown_pct - 1e-9:
        return KillSwitchCheck(
            tripped=True,
            reason=f"KILL_SWITCH_MAX_DRAWDOWN ({dd_pct * 100:.2f}% >= {ks.max_drawdown_pct * 100:.1f}%)",
            daily_loss_pct=round(daily_loss_pct * 100.0, 2),
            drawdown_pct=round(dd_pct * 100.0, 2),
        )
    if consecutive_api_errors >= ks.max_consecutive_api_errors:
        return KillSwitchCheck(
            tripped=True,
            reason=f"KILL_SWITCH_API_ERRORS ({consecutive_api_errors})",
            daily_loss_pct=round(daily_loss_pct * 100.0, 2),
            drawdown_pct=round(dd_pct * 100.0, 2),
        )
    return KillSwitchCheck(
        tripped=False,
        daily_loss_pct=round(daily_loss_pct * 100.0, 2),
        drawdown_pct=round(dd_pct * 100.0, 2),
    )
