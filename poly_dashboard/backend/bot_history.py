"""Period-aware PnL & Deals history computation for individual bots and portfolio.

Supports 5 periods with strict timezone alignment (default: Asia/Tomsk, UTC+7):
- ``today``: strictly 00:00:00 of the current day in ``tz_name`` up to ``now``
- ``24h``:   rolling 24-hour intraday window
- ``7d``:    7 calendar days in ``tz_name``
- ``30d``:   30 calendar days in ``tz_name``
- ``all``:   full history since bot/portfolio launch

All period deltas (realized, MTM, % return, buys/closes/W/L/turnover/payout) are
recalculated strictly relative to the beginning of the selected window.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VALID_PERIODS: tuple[str, ...] = ("today", "24h", "7d", "30d", "all")
DEFAULT_TZ_NAME = "Asia/Tomsk"
_TOMSK_FALLBACK_TZ = timezone(timedelta(hours=7))

_RU_SHORT_MONTHS = (
    "",
    "янв",
    "фев",
    "мар",
    "апр",
    "май",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)


def resolve_timezone(tz_name: str | None = None):
    name = (tz_name or DEFAULT_TZ_NAME).strip() or DEFAULT_TZ_NAME
    try:
        return ZoneInfo(name), name
    except ZoneInfoNotFoundError:
        if name == DEFAULT_TZ_NAME:
            return _TOMSK_FALLBACK_TZ, DEFAULT_TZ_NAME
        return timezone.utc, "UTC"


def normalize_period(period: str | None, strict: bool = False) -> str:
    raw = str(period or "24h").strip().lower()
    if raw in VALID_PERIODS:
        return raw
    if strict:
        raise ValueError(f"Unsupported period '{period}'. Allowed: {', '.join(VALID_PERIODS)}")
    return "24h"


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        num = float(val)
        return num if num == num else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T00:00:00+00:00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_local_iso(dt: datetime, tz) -> str:
    return dt.astimezone(tz).isoformat(timespec="seconds")


def _fmt_hhmm(dt: datetime, tz) -> str:
    return dt.astimezone(tz).strftime("%H:%M")


def _fmt_short_day(iso_date: str) -> str:
    parts = iso_date.split("-")
    if len(parts) != 3:
        return iso_date
    try:
        m = int(parts[1])
        d = int(parts[2])
        if 1 <= m <= 12:
            return f"{d} {_RU_SHORT_MONTHS[m]}"
    except ValueError:
        pass
    return iso_date


def _fmt_tooltip_dt(dt: datetime, tz) -> str:
    loc = dt.astimezone(tz)
    return f"{loc.day:02d} {_RU_SHORT_MONTHS[loc.month]}, {loc.strftime('%H:%M')}"


def _fmt_axis_dt(dt: datetime, tz) -> str:
    loc = dt.astimezone(tz)
    return f"{loc.day} {_RU_SHORT_MONTHS[loc.month]} {loc.strftime('%H:%M')}"


def _fmt_delta_note(pnl: float) -> str:
    return f"-${abs(pnl):.2f}" if pnl < 0 else f"+${abs(pnl):.2f}"


def _shorten_title(raw: str | None) -> str:
    if not raw:
        return ""
    s = str(raw).strip()
    return f"{s[:32]}…" if len(s) > 34 else s


def get_local_day_start_utc(date_key: str, tz) -> datetime:
    y, m, d = (int(x) for x in date_key.split("-"))
    local_start = datetime(y, m, d, 0, 0, 0, tzinfo=tz)
    return local_start.astimezone(timezone.utc)


def get_local_day_end_utc(date_key: str, tz) -> datetime:
    y, m, d = (int(x) for x in date_key.split("-"))
    local_end = datetime(y, m, d, 23, 59, 59, tzinfo=tz)
    return local_end.astimezone(timezone.utc)


def _shift_date_key(date_key: str, delta_days: int) -> str:
    y, m, d = (int(x) for x in date_key.split("-"))
    dt = datetime(y, m, d, 12, 0, 0, tzinfo=timezone.utc) + timedelta(days=delta_days)
    return dt.strftime("%Y-%m-%d")


def _extract_bot_trade_records(
    bot: dict[str, Any],
    now_utc: datetime,
    fallback_events: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract strictly bot-local buy records, realized close events, and closed positions."""
    bot_id = str(bot.get("id") or "")
    details = bot.get("details") or {}
    raw_log = details.get("trades_log") or details.get("signals_log") or []

    buys: list[dict[str, Any]] = []
    closes: list[dict[str, Any]] = []

    for row in raw_log:
        if not isinstance(row, dict):
            continue
        act = str(row.get("action") or "").upper()
        if act not in ("BUY", "SELL", "RESOLVE", "TAKE_PROFIT", "ARB_EARLY_EXIT", "BOND_EARLY_EXIT", "BOND_DISPUTE_STOP", "TRACKER_TP", "REWARD_PAYOUT", "MERGE", "ADVERSE_UNLOAD"):
            continue
        dt = parse_iso_utc(row.get("timestamp"))
        if dt is None or dt > now_utc:
            continue
        title = (
            row.get("market_question")
            or row.get("question")
            or row.get("match_title")
            or (f"{row.get('city')} · {row.get('bucket_label')}" if row.get("city") else None)
            or ""
        )
        if act == "BUY":
            buys.append(
                {
                    "dt": dt,
                    "size_usd": max(0.0, _safe_float(row.get("size_usd"))),
                    "title": _shorten_title(title),
                }
            )
        else:
            if row.get("pnl_usd") is None:
                continue
            pnl = _safe_float(row.get("pnl_usd"))
            size_raw = row.get("size_usd")
            fee = max(0.0, _safe_float(row.get("fee_usd")))
            payout = max(0.0, _safe_float(size_raw) - fee) if size_raw is not None else max(0.0, pnl)
            closes.append(
                {
                    "dt": dt,
                    "pnl": pnl,
                    "payout": payout,
                    "title": _shorten_title(title),
                }
            )

    # Fallback to filtered snapshot.events if trades_log was absent (e.g., minimal test fixture)
    if not buys and not closes and fallback_events:
        for ev in fallback_events:
            if str(ev.get("bot_id") or "") != bot_id:
                continue
            act = str(ev.get("action") or "").upper()
            if act not in ("BUY", "SELL", "RESOLVE", "TAKE_PROFIT", "ARB_EARLY_EXIT", "BOND_EARLY_EXIT", "BOND_DISPUTE_STOP", "TRACKER_TP", "REWARD_PAYOUT", "MERGE", "ADVERSE_UNLOAD"):
                continue
            dt = parse_iso_utc(ev.get("timestamp"))
            if dt is None or dt > now_utc:
                continue
            if act == "BUY":
                buys.append(
                    {
                        "dt": dt,
                        "size_usd": max(0.0, _safe_float(ev.get("size_usd"))),
                        "title": _shorten_title(ev.get("title")),
                    }
                )
            elif ev.get("pnl_usd") is not None:
                pnl = _safe_float(ev.get("pnl_usd"))
                size_raw = ev.get("size_usd")
                payout = max(0.0, _safe_float(size_raw)) if size_raw is not None else max(0.0, pnl)
                closes.append(
                    {
                        "dt": dt,
                        "pnl": pnl,
                        "payout": payout,
                        "title": _shorten_title(ev.get("title")),
                    }
                )

    closed_pos_records: list[dict[str, Any]] = []
    for pos in bot.get("closed_positions") or []:
        if not isinstance(pos, dict):
            continue
        dt = parse_iso_utc(pos.get("closed_at")) or parse_iso_utc(pos.get("opened_at"))
        if dt is None or dt > now_utc:
            continue
        pnl_raw = pos.get("realized_pnl_usd") if pos.get("realized_pnl_usd") is not None else pos.get("pnl_usd")
        pnl = _safe_float(pnl_raw) if pnl_raw is not None else None
        entry_cost = max(0.0, _safe_float(pos.get("entry_cost_usd"), _safe_float(pos.get("cost_usd"))))
        payout_raw = pos.get("payout_usd")
        if payout_raw is not None:
            payout = max(0.0, _safe_float(payout_raw))
        elif pnl is not None:
            payout = max(0.0, entry_cost + pnl)
        else:
            payout = 0.0
        closed_pos_records.append(
            {
                "dt": dt,
                "opened_dt": parse_iso_utc(pos.get("opened_at")),
                "pnl": pnl,
                "cost_usd": entry_cost,
                "payout": payout,
                "title": _shorten_title(pos.get("market_label") or pos.get("city") or ""),
            }
        )

    # Fallback to closed_positions for realized close curve if log had none
    if not closes and closed_pos_records:
        for cp in closed_pos_records:
            if cp["pnl"] is not None:
                closes.append(
                    {
                        "dt": cp["dt"],
                        "pnl": cp["pnl"],
                        "payout": cp["payout"],
                        "title": cp["title"],
                    }
                )

    # Fallback to open + closed positions opened_at if BUY logs were absent
    if not buys:
        for pos in list(bot.get("open_positions") or []) + list(bot.get("closed_positions") or []):
            if not isinstance(pos, dict):
                continue
            dt = parse_iso_utc(pos.get("opened_at"))
            if dt is not None and dt <= now_utc:
                buys.append(
                    {
                        "dt": dt,
                        "size_usd": max(0.0, _safe_float(pos.get("entry_cost_usd"), _safe_float(pos.get("cost_usd")))),
                        "title": _shorten_title(pos.get("market_label") or ""),
                    }
                )

    buys.sort(key=lambda x: x["dt"])
    closes.sort(key=lambda x: x["dt"])
    closed_pos_records.sort(key=lambda x: x["dt"])
    return buys, closes, closed_pos_records


def _parse_mtm_history(
    raw_history: list[dict[str, Any]] | None,
    now_utc: datetime,
) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for row in raw_history or []:
        if not isinstance(row, dict):
            continue
        dt = parse_iso_utc(row.get("ts_utc"))
        if dt is None or dt > now_utc:
            continue
        realized = round(_safe_float(row.get("realized_pnl")), 2)
        unrealized = round(_safe_float(row.get("unrealized_mtm")), 2)
        total_raw = row.get("total_mtm_pnl")
        total = round(_safe_float(total_raw), 2) if total_raw is not None else round(realized + unrealized, 2)
        parsed.append(
            {
                "dt": dt,
                "realized_pnl": realized,
                "unrealized_mtm": unrealized,
                "total_mtm_pnl": total,
            }
        )
    parsed.sort(key=lambda item: item["dt"])
    return parsed


def _build_history_core(
    *,
    entity_id: str,
    env: str,
    initial_balance_usd: float,
    current_realized_pnl_usd: float,
    current_mtm_pnl_usd: float,
    open_holds: list[tuple[datetime, float]],
    buys: list[dict[str, Any]],
    closes: list[dict[str, Any]],
    closed_pos_records: list[dict[str, Any]],
    daily_pnl_series: list[dict[str, Any]],
    daily_activity_rows: list[dict[str, Any]],
    mtm_history: list[dict[str, Any]] | None = None,
    now_utc: datetime,
    period: str,
    tz_name: str,
) -> dict[str, Any]:
    tz, resolved_tz_name = resolve_timezone(tz_name)
    today_key = now_utc.astimezone(tz).strftime("%Y-%m-%d")

    initial_bal = initial_balance_usd if initial_balance_usd > 0 else 200.0
    curr_realized = round(current_realized_pnl_usd, 2)
    curr_mtm = round(current_mtm_pnl_usd, 2)
    curr_unrealized = round(curr_mtm - curr_realized, 2)

    mtm_snaps = _parse_mtm_history(mtm_history, now_utc)
    first_mtm_dt: datetime | None = mtm_snaps[0]["dt"] if mtm_snaps else None

    # Last recorded real MTM snapshot per local calendar day
    last_mtm_by_local_day: dict[str, dict[str, Any]] = {}
    for snap in mtm_snaps:
        dk = snap["dt"].astimezone(tz).strftime("%Y-%m-%d")
        last_mtm_by_local_day[dk] = snap

    # Only count daily rows with actual trading activity (ignore skip-only rows)
    active_daily_by_date: dict[str, float] = {}
    sorted_daily_dates: list[str] = []
    for row in daily_pnl_series:
        dkey = str(row.get("date") or "")
        if not dkey:
            continue
        has_row_act = (
            _safe_int(row.get("buys")) > 0
            or _safe_int(row.get("closes")) > 0
            or abs(_safe_float(row.get("realized_pnl_usd"))) > 0.004
            or abs(_safe_float(row.get("mtm_pnl_usd"))) > 0.004
        )
        if not has_row_act:
            continue
        active_daily_by_date[dkey] = round(_safe_float(row.get("realized_pnl_usd")), 2)
        sorted_daily_dates.append(dkey)
    sorted_daily_dates.sort()

    nonzero_mtm_dts = [
        s["dt"]
        for s in mtm_snaps
        if abs(s["realized_pnl"]) > 0.004
        or abs(s["unrealized_mtm"]) > 0.004
        or abs(s["total_mtm_pnl"]) > 0.004
    ]

    has_activity = (
        len(open_holds) > 0
        or len(buys) > 0
        or len(closes) > 0
        or len(closed_pos_records) > 0
        or len(sorted_daily_dates) > 0
        or len(nonzero_mtm_dts) > 0
        or abs(curr_realized) > 0.004
        or abs(curr_mtm) > 0.004
    )

    all_trade_dts = (
        [b["dt"] for b in buys]
        + [c["dt"] for c in closes]
        + [dt for dt, _ in open_holds]
        + nonzero_mtm_dts
    )
    earliest_event_dt = min(all_trade_dts) if all_trade_dts else (now_utc - timedelta(hours=4))
    earliest_event_utc_date = earliest_event_dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
    earliest_daily_dt = (
        parse_iso_utc(f"{sorted_daily_dates[0]}T00:00:00Z")
        if (sorted_daily_dates and sorted_daily_dates[0] < earliest_event_utc_date)
        else None
    )
    earliest_overall_dt = (
        min(earliest_event_dt, earliest_daily_dt) if earliest_daily_dt is not None else earliest_event_dt
    )

    realized_sum_all = sum(c["pnl"] for c in closes)
    has_realized_events = len(closes) > 0
    realized_diff = (curr_realized - realized_sum_all) if has_realized_events else 0.0
    pre_events_realized_base = realized_diff if abs(realized_diff) > 0.15 else 0.0
    tiny_rounding_offset = realized_diff if abs(realized_diff) <= 0.15 else 0.0

    def eval_daily_realized_lookup(date_key: str, strict_prior_day: bool = False) -> float | None:
        if not strict_prior_day and date_key in active_daily_by_date:
            return active_daily_by_date[date_key]
        last_prior: str | None = None
        for d in sorted_daily_dates:
            if (d < date_key) if strict_prior_day else (d <= date_key):
                last_prior = d
            else:
                break
        if last_prior is not None:
            return active_daily_by_date[last_prior]
        return None

    def eval_realized_at(ts: datetime, strict_before: bool = False) -> float:
        if not has_activity:
            return 0.0
        if not strict_before and ts >= now_utc:
            return curr_realized
        if ts < earliest_overall_dt:
            return 0.0
        if ts < earliest_event_dt:
            prior = eval_daily_realized_lookup(ts.astimezone(timezone.utc).strftime("%Y-%m-%d"), strict_prior_day=True)
            return prior if prior is not None else 0.0

        r_val = pre_events_realized_base
        for c in closes:
            if (c["dt"] < ts) if strict_before else (c["dt"] <= ts):
                r_val += c["pnl"]
        if (
            has_realized_events
            and abs(tiny_rounding_offset) <= 0.15
            and (ts > closes[-1]["dt"] if strict_before else ts >= closes[-1]["dt"])
        ):
            r_val += tiny_rounding_offset
        return round(r_val, 2)

    def eval_calendar_day_end_realized(date_key: str) -> float:
        if not has_activity:
            return 0.0
        if date_key >= today_key:
            return curr_realized
        day_end = get_local_day_end_utc(date_key, tz)
        if day_end < earliest_overall_dt:
            return 0.0
        if day_end >= earliest_event_dt:
            return eval_realized_at(day_end)
        prior = eval_daily_realized_lookup(date_key)
        return prior if prior is not None else 0.0

    def latest_mtm_at_or_before(ts: datetime) -> dict[str, Any] | None:
        if first_mtm_dt is None or ts < first_mtm_dt:
            return None
        chosen: dict[str, Any] | None = None
        for snap in mtm_snaps:
            if snap["dt"] <= ts:
                chosen = snap
            else:
                break
        return chosen

    # Determine exact window start & honest baseline for each of the 5 periods
    window_start_dt: datetime
    if period == "today":
        window_start_dt = get_local_day_start_utc(today_key, tz)
        base_realized = eval_realized_at(window_start_dt, strict_before=True)
        base_snap = latest_mtm_at_or_before(window_start_dt)
        base_mtm = base_snap["total_mtm_pnl"] if base_snap is not None else base_realized
    elif period == "24h":
        window_start_dt = now_utc - timedelta(hours=24)
        base_realized = eval_realized_at(window_start_dt, strict_before=True)
        base_snap = latest_mtm_at_or_before(window_start_dt)
        base_mtm = base_snap["total_mtm_pnl"] if base_snap is not None else base_realized
    elif period == "7d":
        first_day_key = _shift_date_key(today_key, -6)
        baseline_day_key = _shift_date_key(today_key, -7)
        window_start_dt = get_local_day_start_utc(first_day_key, tz)
        base_realized = eval_calendar_day_end_realized(baseline_day_key)
        base_snap = latest_mtm_at_or_before(get_local_day_end_utc(baseline_day_key, tz))
        base_mtm = base_snap["total_mtm_pnl"] if base_snap is not None else base_realized
    elif period == "30d":
        first_day_key = _shift_date_key(today_key, -29)
        baseline_day_key = _shift_date_key(today_key, -30)
        window_start_dt = get_local_day_start_utc(first_day_key, tz)
        base_realized = eval_calendar_day_end_realized(baseline_day_key)
        base_snap = latest_mtm_at_or_before(get_local_day_end_utc(baseline_day_key, tz))
        base_mtm = base_snap["total_mtm_pnl"] if base_snap is not None else base_realized
    else:  # all
        window_start_dt = earliest_overall_dt
        base_realized, base_mtm = 0.0, 0.0

    def _eval_intraday_mtm(
        node: dict[str, Any],
        r_abs: float,
        is_first: bool,
        is_last: bool,
    ) -> tuple[float | None, float | None, bool]:
        if not has_activity:
            return 0.0, 0.0, False
        if is_last:
            return curr_mtm, curr_unrealized, True
        snap = node.get("mtm_snap")
        if snap is not None:
            return snap["total_mtm_pnl"], snap["unrealized_mtm"], True
        if first_mtm_dt is None or node["dt"] < first_mtm_dt:
            return None, None, False
        prev_snap = latest_mtm_at_or_before(node["dt"])
        if prev_snap is None:
            return None, None, False
        m_val = prev_snap["total_mtm_pnl"]
        u_val = prev_snap["unrealized_mtm"] if (is_first or node["kind"] == "grid") else round(m_val - r_abs, 2)
        return m_val, u_val, True

    # Build profit_series
    profit_series: list[dict[str, Any]] = []
    if period in ("today", "24h"):
        grouped_closes: list[dict[str, Any]] = []
        for c in closes:
            if c["dt"] < window_start_dt or c["dt"] > now_utc:
                continue
            note = f"{c['title']} ({_fmt_delta_note(c['pnl'])})" if c["title"] else _fmt_delta_note(c["pnl"])
            if grouped_closes and (c["dt"] - grouped_closes[-1]["dt"]).total_seconds() <= 120:
                grouped_closes[-1]["dt"] = c["dt"]
                grouped_closes[-1]["notes"].append(note)
            else:
                grouped_closes.append({"dt": c["dt"], "notes": [note]})

        window_mtm_snaps = [
            s for s in mtm_snaps if window_start_dt <= s["dt"] <= now_utc
        ]

        nodes: list[dict[str, Any]] = [{"dt": window_start_dt, "kind": "start", "notes": [], "mtm_snap": None}]
        elapsed_hours = max(0.0, (now_utc - window_start_dt).total_seconds() / 3600.0)
        if period == "24h":
            step_hours = 3.0
        elif elapsed_hours <= 1.5:
            step_hours = 0.5
        elif elapsed_hours <= 5.0:
            step_hours = 1.0
        elif elapsed_hours <= 12.0:
            step_hours = 2.0
        else:
            step_hours = 3.0

        step_td = timedelta(hours=step_hours)
        cursor = window_start_dt + step_td
        while cursor < now_utc - timedelta(minutes=15):
            near_close = any(abs((gc["dt"] - cursor).total_seconds()) < 1500 for gc in grouped_closes)
            near_mtm = any(abs((s["dt"] - cursor).total_seconds()) < 1500 for s in window_mtm_snaps)
            if not near_close and not near_mtm:
                nodes.append({"dt": cursor, "kind": "grid", "notes": [], "mtm_snap": None})
            cursor += step_td

        for gc in grouped_closes:
            if (gc["dt"] - window_start_dt).total_seconds() < 60:
                nodes[0]["notes"].extend(gc["notes"])
            else:
                nodes.append({"dt": gc["dt"], "kind": "close", "notes": gc["notes"], "mtm_snap": None})

        for snap in window_mtm_snaps:
            if (now_utc - snap["dt"]).total_seconds() < 60:
                continue
            if (snap["dt"] - window_start_dt).total_seconds() < 60:
                nodes[0]["mtm_snap"] = snap
                continue
            merged = False
            for n in nodes:
                if n["kind"] == "close" and abs((n["dt"] - snap["dt"]).total_seconds()) <= 60:
                    n["mtm_snap"] = snap
                    merged = True
                    break
            if not merged:
                nodes.append({"dt": snap["dt"], "kind": "mtm", "notes": [], "mtm_snap": snap})

        nodes.append({"dt": now_utc, "kind": "now", "notes": [], "mtm_snap": None})
        nodes.sort(key=lambda n: n["dt"])

        enriched: list[dict[str, Any]] = []
        for cur in nodes:
            prev = enriched[-1] if enriched else None
            if prev and cur["kind"] == "close" and (cur["dt"] - prev["dt"]).total_seconds() > 7200:
                gap_sec = (cur["dt"] - prev["dt"]).total_seconds()
                hold_dt = cur["dt"] - timedelta(seconds=min(1800, int(gap_sec * 0.15)))
                enriched.append({"dt": hold_dt, "kind": "hold", "notes": [], "mtm_snap": None})
            if (
                cur["kind"] == "now"
                and prev
                and prev["kind"] in ("close", "mtm")
                and (cur["dt"] - prev["dt"]).total_seconds() < 60
            ):
                prev["kind"] = "now"
                prev["dt"] = now_utc
                prev["mtm_snap"] = None
                continue
            enriched.append(cur)

        for idx, node in enumerate(enriched):
            is_first = idx == 0
            is_last = idx == len(enriched) - 1
            if is_first and not node["notes"]:
                r_abs = base_realized
            elif is_last:
                r_abs = curr_realized
            elif not has_realized_events and abs(pre_events_realized_base) <= 0.004 and node.get("mtm_snap") is not None:
                r_abs = node["mtm_snap"]["realized_pnl"]
            else:
                r_abs = eval_realized_at(node["dt"])
            m_abs, u_abs, has_mtm = _eval_intraday_mtm(node, r_abs, is_first, is_last)
            profit_series.append(
                {
                    "timestamp_utc": _fmt_utc_iso(node["dt"]),
                    "label": "Сейчас" if is_last else _fmt_hhmm(node["dt"], tz),
                    "tooltip_label": f"Сейчас · {_fmt_tooltip_dt(node['dt'], tz)}" if is_last else _fmt_tooltip_dt(node["dt"], tz),
                    "realized_pnl_usd": round(r_abs - base_realized, 2),
                    "mtm_pnl_usd": round(m_abs - base_mtm, 2) if m_abs is not None else None,
                    "unrealized_mtm_usd": round(u_abs, 2) if u_abs is not None else None,
                    "has_mtm_snapshot": has_mtm,
                    "event_note": " · ".join(node["notes"]) if node["notes"] else None,
                    "is_live": is_last,
                }
            )
    elif period in ("7d", "30d"):
        day_count = 7 if period == "7d" else 30
        for offset in range(day_count - 1, -1, -1):
            dkey = _shift_date_key(today_key, -offset)
            is_last = offset == 0
            short_day = _fmt_short_day(dkey)
            r_abs = curr_realized if is_last else eval_calendar_day_end_realized(dkey)
            ts = now_utc if is_last else get_local_day_end_utc(dkey, tz)
            if not has_activity:
                m_abs: float | None = 0.0
                u_abs: float | None = 0.0
                has_mtm = False
            elif is_last:
                m_abs = curr_mtm
                u_abs = curr_unrealized
                has_mtm = True
            else:
                day_snap = last_mtm_by_local_day.get(dkey)
                if day_snap is not None:
                    m_abs = day_snap["total_mtm_pnl"]
                    u_abs = day_snap["unrealized_mtm"]
                    has_mtm = True
                else:
                    m_abs = None
                    u_abs = None
                    has_mtm = False
            profit_series.append(
                {
                    "timestamp_utc": _fmt_utc_iso(ts),
                    "label": "Сейчас" if is_last else short_day,
                    "tooltip_label": f"Сейчас · {short_day}" if is_last else short_day,
                    "realized_pnl_usd": round(r_abs - base_realized, 2),
                    "mtm_pnl_usd": round(m_abs - base_mtm, 2) if m_abs is not None else None,
                    "unrealized_mtm_usd": round(u_abs, 2) if u_abs is not None else None,
                    "has_mtm_snapshot": has_mtm,
                    "event_note": None,
                    "is_live": is_last,
                }
            )
    else:  # 'all'
        if not has_activity:
            profit_series = [
                {
                    "timestamp_utc": _fmt_utc_iso(get_local_day_start_utc(today_key, tz)),
                    "label": "Старт",
                    "tooltip_label": f"Старт · {_fmt_short_day(today_key)}",
                    "realized_pnl_usd": 0.0,
                    "mtm_pnl_usd": 0.0,
                    "unrealized_mtm_usd": 0.0,
                    "has_mtm_snapshot": False,
                    "event_note": None,
                    "is_live": False,
                },
                {
                    "timestamp_utc": _fmt_utc_iso(now_utc),
                    "label": "Сейчас",
                    "tooltip_label": f"Сейчас · {_fmt_tooltip_dt(now_utc, tz)}",
                    "realized_pnl_usd": 0.0,
                    "mtm_pnl_usd": 0.0,
                    "unrealized_mtm_usd": 0.0,
                    "has_mtm_snapshot": False,
                    "event_note": None,
                    "is_live": True,
                },
            ]
        else:
            total_hours = (now_utc - earliest_overall_dt).total_seconds() / 3600.0
            if total_hours >= 48.0 or len(sorted_daily_dates) >= 3:
                first_date_key = earliest_overall_dt.astimezone(tz).strftime("%Y-%m-%d")
                start_anchor = _shift_date_key(first_date_key, -1)
                day_diff = max(
                    1,
                    int(
                        (
                            datetime.strptime(today_key, "%Y-%m-%d")
                            - datetime.strptime(first_date_key, "%Y-%m-%d")
                        ).days
                    ),
                )
                anchor_snap = last_mtm_by_local_day.get(start_anchor)
                profit_series.append(
                    {
                        "timestamp_utc": _fmt_utc_iso(get_local_day_end_utc(start_anchor, tz)),
                        "label": "Старт",
                        "tooltip_label": f"Старт · {_fmt_short_day(start_anchor)}",
                        "realized_pnl_usd": 0.0,
                        "mtm_pnl_usd": anchor_snap["total_mtm_pnl"] if anchor_snap is not None else None,
                        "unrealized_mtm_usd": anchor_snap["unrealized_mtm"] if anchor_snap is not None else None,
                        "has_mtm_snapshot": anchor_snap is not None,
                        "event_note": None,
                        "is_live": False,
                    }
                )
                for i in range(day_diff + 1):
                    dkey = _shift_date_key(first_date_key, i)
                    is_last = i == day_diff
                    short_day = _fmt_short_day(dkey)
                    r_abs = curr_realized if is_last else eval_calendar_day_end_realized(dkey)
                    ts = now_utc if is_last else get_local_day_end_utc(dkey, tz)
                    if is_last:
                        m_abs = curr_mtm
                        u_abs = curr_unrealized
                        has_mtm = True
                    else:
                        day_snap = last_mtm_by_local_day.get(dkey)
                        if day_snap is not None:
                            m_abs = day_snap["total_mtm_pnl"]
                            u_abs = day_snap["unrealized_mtm"]
                            has_mtm = True
                        else:
                            m_abs = None
                            u_abs = None
                            has_mtm = False
                    profit_series.append(
                        {
                            "timestamp_utc": _fmt_utc_iso(ts),
                            "label": "Сейчас" if is_last else short_day,
                            "tooltip_label": f"Сейчас · {short_day}" if is_last else short_day,
                            "realized_pnl_usd": r_abs,
                            "mtm_pnl_usd": m_abs,
                            "unrealized_mtm_usd": u_abs,
                            "has_mtm_snapshot": has_mtm,
                            "event_note": None,
                            "is_live": is_last,
                        }
                    )
            else:
                span_sec = max(300.0, (now_utc - earliest_event_dt).total_seconds())
                start_dt = earliest_event_dt - timedelta(seconds=min(1200, max(300, int(span_sec * 0.04))))
                nodes = [{"dt": start_dt, "kind": "start", "notes": [], "mtm_snap": None}]
                buy_gap_sec = max(2700.0, (now_utc - start_dt).total_seconds() * 0.14)
                last_buy_dt: datetime | None = None
                for b in buys:
                    if (b["dt"] - start_dt).total_seconds() <= 60 or (now_utc - b["dt"]).total_seconds() <= 120:
                        continue
                    if last_buy_dt is None or (b["dt"] - last_buy_dt).total_seconds() >= buy_gap_sec:
                        if not any(abs((c["dt"] - b["dt"]).total_seconds()) < 900 for c in closes):
                            nodes.append({"dt": b["dt"], "kind": "buy", "notes": [], "mtm_snap": None})
                            last_buy_dt = b["dt"]

                grouped_closes = []
                for c in closes:
                    if c["dt"] < start_dt:
                        continue
                    note = f"{c['title']} ({_fmt_delta_note(c['pnl'])})" if c["title"] else _fmt_delta_note(c["pnl"])
                    if grouped_closes and (c["dt"] - grouped_closes[-1]["dt"]).total_seconds() <= 120:
                        grouped_closes[-1]["dt"] = c["dt"]
                        grouped_closes[-1]["notes"].append(note)
                    else:
                        grouped_closes.append({"dt": c["dt"], "notes": [note]})
                for gc in grouped_closes:
                    nodes.append({"dt": gc["dt"], "kind": "close", "notes": gc["notes"], "mtm_snap": None})

                for snap in mtm_snaps:
                    if snap["dt"] < start_dt or (now_utc - snap["dt"]).total_seconds() < 60:
                        continue
                    merged = False
                    for n in nodes:
                        if n["kind"] in ("close", "buy", "start") and abs((n["dt"] - snap["dt"]).total_seconds()) <= 60:
                            n["mtm_snap"] = snap
                            merged = True
                            break
                    if not merged:
                        nodes.append({"dt": snap["dt"], "kind": "mtm", "notes": [], "mtm_snap": snap})

                nodes.append({"dt": now_utc, "kind": "now", "notes": [], "mtm_snap": None})
                nodes.sort(key=lambda n: n["dt"])

                for idx, node in enumerate(nodes):
                    is_first = idx == 0
                    is_last = idx == len(nodes) - 1
                    if is_first:
                        r_abs = 0.0
                    elif is_last:
                        r_abs = curr_realized
                    elif not has_realized_events and abs(pre_events_realized_base) <= 0.004 and node.get("mtm_snap") is not None:
                        r_abs = node["mtm_snap"]["realized_pnl"]
                    else:
                        r_abs = eval_realized_at(node["dt"])
                    m_abs, u_abs, has_mtm = _eval_intraday_mtm(node, r_abs, is_first, is_last)
                    profit_series.append(
                        {
                            "timestamp_utc": _fmt_utc_iso(node["dt"]),
                            "label": "Старт" if is_first else ("Сейчас" if is_last else _fmt_axis_dt(node["dt"], tz)),
                            "tooltip_label": (
                                f"Старт · {_fmt_tooltip_dt(node['dt'], tz)}"
                                if is_first
                                else (
                                    f"Сейчас · {_fmt_tooltip_dt(node['dt'], tz)}"
                                    if is_last
                                    else _fmt_tooltip_dt(node["dt"], tz)
                                )
                            ),
                            "realized_pnl_usd": r_abs,
                            "mtm_pnl_usd": m_abs,
                            "unrealized_mtm_usd": u_abs,
                            "has_mtm_snapshot": has_mtm,
                            "event_note": " · ".join(node["notes"]) if node["notes"] else None,
                            "is_live": is_last,
                        }
                    )

    # Build deals_series + exact period trade summary (buys, closes, W/L, turnover, payout)
    deals_series: list[dict[str, Any]] = []
    use_closed_positions_for_wl = len(closed_pos_records) > 0
    close_source = closed_pos_records if use_closed_positions_for_wl else closes

    if period in ("today", "24h"):
        total_sec = max(60.0, (now_utc - window_start_dt).total_seconds())
        if period == "24h":
            bucket_count = 6
            bucket_sec = 4 * 3600.0
        else:
            elapsed_h = total_sec / 3600.0
            if elapsed_h <= 4.0:
                step_h = 1.0
            elif elapsed_h <= 12.0:
                step_h = 2.0
            else:
                step_h = 3.0
            bucket_sec = step_h * 3600.0
            bucket_count = max(1, int((total_sec + bucket_sec - 1) // bucket_sec))

        for i in range(bucket_count):
            b_start = window_start_dt + timedelta(seconds=i * bucket_sec)
            b_end = min(now_utc, window_start_dt + timedelta(seconds=(i + 1) * bucket_sec))
            lbl = _fmt_hhmm(b_end, tz)
            deals_series.append(
                {
                    "key": f"{period}-{i}",
                    "label": lbl,
                    "tooltip_label": f"{_fmt_hhmm(b_start, tz)} – {lbl}",
                    "buys": 0,
                    "closes": 0,
                    "total_deals": 0,
                    "wins": 0,
                    "losses": 0,
                    "turnover_usd": 0.0,
                    "payout_usd": 0.0,
                    "realized_pnl_usd": 0.0,
                }
            )

        for b in buys:
            if b["dt"] < window_start_dt or b["dt"] > now_utc:
                continue
            idx = min(bucket_count - 1, max(0, int((b["dt"] - window_start_dt).total_seconds() // bucket_sec)))
            deals_series[idx]["buys"] += 1
            deals_series[idx]["total_deals"] += 1
            deals_series[idx]["turnover_usd"] = round(deals_series[idx]["turnover_usd"] + b["size_usd"], 2)

        for c in close_source:
            if c["dt"] < window_start_dt or c["dt"] > now_utc:
                continue
            idx = min(bucket_count - 1, max(0, int((c["dt"] - window_start_dt).total_seconds() // bucket_sec)))
            deals_series[idx]["closes"] += 1
            deals_series[idx]["total_deals"] += 1
            deals_series[idx]["payout_usd"] = round(deals_series[idx]["payout_usd"] + _safe_float(c.get("payout")), 2)
            pnl_val = c.get("pnl")
            if pnl_val is not None:
                deals_series[idx]["realized_pnl_usd"] = round(deals_series[idx]["realized_pnl_usd"] + pnl_val, 2)
                if pnl_val > 0.004:
                    deals_series[idx]["wins"] += 1
                elif pnl_val < -0.004:
                    deals_series[idx]["losses"] += 1
    else:
        # Multi-day (7d / 30d / all): build exact local-tz buckets from loaded events,
        # falling back to daily_activity_rows for days preceding loaded events
        if period == "7d":
            day_count = 7
        elif period == "30d":
            day_count = 30
        else:
            if has_activity:
                first_dk = earliest_overall_dt.astimezone(tz).strftime("%Y-%m-%d")
                diff = (
                    datetime.strptime(today_key, "%Y-%m-%d") - datetime.strptime(first_dk, "%Y-%m-%d")
                ).days + 1
                day_count = max(7, min(30, diff))
            else:
                day_count = 7

        daily_by_date = {str(r.get("date") or ""): r for r in daily_activity_rows if r.get("date")}
        ev_by_local_date: dict[str, dict[str, Any]] = {}
        for b in buys:
            dk = b["dt"].astimezone(tz).strftime("%Y-%m-%d")
            st = ev_by_local_date.setdefault(
                dk,
                {"buys": 0, "closes": 0, "wins": 0, "losses": 0, "turnover_usd": 0.0, "payout_usd": 0.0, "realized_pnl_usd": 0.0},
            )
            st["buys"] += 1
            st["turnover_usd"] = round(st["turnover_usd"] + b["size_usd"], 2)
        for c in close_source:
            dk = c["dt"].astimezone(tz).strftime("%Y-%m-%d")
            st = ev_by_local_date.setdefault(
                dk,
                {"buys": 0, "closes": 0, "wins": 0, "losses": 0, "turnover_usd": 0.0, "payout_usd": 0.0, "realized_pnl_usd": 0.0},
            )
            st["closes"] += 1
            st["payout_usd"] = round(st["payout_usd"] + _safe_float(c.get("payout")), 2)
            pnl_val = c.get("pnl")
            if pnl_val is not None:
                st["realized_pnl_usd"] = round(st["realized_pnl_usd"] + pnl_val, 2)
                if pnl_val > 0.004:
                    st["wins"] += 1
                elif pnl_val < -0.004:
                    st["losses"] += 1

        for offset in range(day_count - 1, -1, -1):
            dk = _shift_date_key(today_key, -offset)
            day_end = get_local_day_end_utc(dk, tz)
            if dk in ev_by_local_date or day_end >= earliest_event_dt:
                st = ev_by_local_date.get(
                    dk,
                    {"buys": 0, "closes": 0, "wins": 0, "losses": 0, "turnover_usd": 0.0, "payout_usd": 0.0, "realized_pnl_usd": 0.0},
                )
                b_cnt = st["buys"]
                c_cnt = st["closes"]
                w_cnt = st["wins"]
                l_cnt = st["losses"]
                turn = st["turnover_usd"]
                pay = st["payout_usd"]
                rpnl = st["realized_pnl_usd"]
            else:
                row = daily_by_date.get(dk, {})
                b_cnt = _safe_int(row.get("buys"))
                c_cnt = _safe_int(row.get("closes"))
                w_cnt = _safe_int(row.get("wins"))
                l_cnt = _safe_int(row.get("losses"))
                turn = round(_safe_float(row.get("buy_volume_usd")), 2)
                pay = round(_safe_float(row.get("payout_usd")), 2)
                rpnl = round(_safe_float(row.get("realized_pnl_usd")), 2)

            lbl = _fmt_short_day(dk)
            deals_series.append(
                {
                    "key": dk,
                    "label": lbl,
                    "tooltip_label": lbl,
                    "buys": b_cnt,
                    "closes": c_cnt,
                    "total_deals": b_cnt + c_cnt,
                    "wins": w_cnt,
                    "losses": l_cnt,
                    "turnover_usd": turn,
                    "payout_usd": pay,
                    "realized_pnl_usd": rpnl,
                }
            )

    period_realized_delta = round(curr_realized - base_realized, 2)
    period_mtm_delta = round(curr_mtm - base_mtm, 2)
    base_equity = max(1.0, initial_bal + base_mtm)
    period_mtm_delta_pct = round((period_mtm_delta / base_equity) * 100.0, 2)

    total_buys = sum(d["buys"] for d in deals_series)
    total_closes = sum(d["closes"] for d in deals_series)
    total_wins = sum(d["wins"] for d in deals_series)
    total_losses = sum(d["losses"] for d in deals_series)
    total_turnover = round(sum(d["turnover_usd"] for d in deals_series), 2)
    total_payout = round(sum(d["payout_usd"] for d in deals_series), 2)

    return {
        "bot_id": entity_id,
        "env": env,
        "period": period,
        "timezone": resolved_tz_name,
        "window_start_utc": _fmt_utc_iso(window_start_dt),
        "window_end_utc": _fmt_utc_iso(now_utc),
        "window_start_local": _fmt_local_iso(window_start_dt, tz),
        "window_end_local": _fmt_local_iso(now_utc, tz),
        "has_activity": has_activity,
        "summary": {
            "initial_balance_usd": round(initial_bal, 2),
            "baseline_realized_pnl_usd": round(base_realized, 2),
            "baseline_mtm_pnl_usd": round(base_mtm, 2),
            "current_realized_pnl_usd": curr_realized,
            "current_mtm_pnl_usd": curr_mtm,
            "period_realized_delta_usd": period_realized_delta,
            "period_mtm_delta_usd": period_mtm_delta,
            "period_mtm_delta_pct": period_mtm_delta_pct,
            "buys": total_buys,
            "closes": total_closes,
            "total_deals": total_buys + total_closes,
            "wins": total_wins,
            "losses": total_losses,
            "turnover_usd": total_turnover,
            "payout_usd": total_payout,
        },
        "profit_series": profit_series,
        "deals_series": deals_series,
    }


def build_bot_history(
    bot: dict[str, Any],
    collected_at: str | None = None,
    *,
    period: str = "24h",
    tz_name: str = DEFAULT_TZ_NAME,
    env: str | None = None,
    events: list[dict[str, Any]] | None = None,
    mtm_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build strictly isolated profit + deals time-series for a single bot."""
    norm_period = normalize_period(period, strict=True)
    now_utc = parse_iso_utc(collected_at) or datetime.now(timezone.utc)
    metrics = bot.get("metrics") or {}
    init_bal = _safe_float(metrics.get("initial_balance_usd"), 200.0)
    curr_realized = _safe_float(metrics.get("realized_pnl_usd"))
    curr_mtm = _safe_float(metrics.get("mtm_equity_usd"), init_bal) - init_bal

    open_holds: list[tuple[datetime, float]] = []
    for p in bot.get("open_positions") or []:
        dt = parse_iso_utc(p.get("opened_at"))
        if dt is not None and dt <= now_utc:
            open_holds.append((dt, _safe_float(p.get("unrealized_pnl_usd"))))
    open_holds.sort(key=lambda x: x[0])

    buys, closes, closed_pos = _extract_bot_trade_records(bot, now_utc, fallback_events=events)
    bot_analytics = bot.get("analytics") or {}
    daily_pnl = list(bot_analytics.get("pnl_series") or [])
    daily_act = list(bot_analytics.get("daily_activity") or bot.get("daily_stats") or [])
    if not daily_pnl and daily_act:
        cum = 0.0
        unreal = curr_mtm - curr_realized
        for idx, row in enumerate(daily_act):
            cum = round(cum + _safe_float(row.get("realized_pnl_usd")), 2)
            is_last = idx == len(daily_act) - 1
            daily_pnl.append(
                {
                    "date": row.get("date"),
                    "realized_pnl_usd": cum,
                    "mtm_pnl_usd": round(cum + (unreal if is_last else 0.0), 2),
                    "buys": _safe_int(row.get("buys")),
                    "closes": _safe_int(row.get("closes")),
                }
            )

    effective_mtm_history = (
        mtm_history if mtm_history is not None else list(bot_analytics.get("mtm_history") or [])
    )
    bot_env = str(env or bot.get("env") or "paper").strip().lower()
    return _build_history_core(
        entity_id=str(bot.get("id") or "unknown"),
        env=bot_env,
        initial_balance_usd=init_bal,
        current_realized_pnl_usd=curr_realized,
        current_mtm_pnl_usd=curr_mtm,
        open_holds=open_holds,
        buys=buys,
        closes=closes,
        closed_pos_records=closed_pos,
        daily_pnl_series=daily_pnl,
        daily_activity_rows=daily_act,
        mtm_history=effective_mtm_history,
        now_utc=now_utc,
        period=norm_period,
        tz_name=tz_name,
    )


def build_portfolio_history(
    snapshot: dict[str, Any],
    *,
    period: str = "24h",
    tz_name: str = DEFAULT_TZ_NAME,
    mtm_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build portfolio-wide profit + deals time-series for the active contour env."""
    norm_period = normalize_period(period, strict=True)
    now_utc = parse_iso_utc(snapshot.get("collected_at")) or datetime.now(timezone.utc)
    summary = snapshot.get("summary") or {}
    init_bal = _safe_float(summary.get("initial_balance_usd"), 6000.0)
    curr_realized = _safe_float(summary.get("realized_pnl_usd"))
    curr_mtm = _safe_float(summary.get("mtm_equity_usd"), init_bal) - init_bal

    open_holds: list[tuple[datetime, float]] = []
    all_buys: list[dict[str, Any]] = []
    all_closes: list[dict[str, Any]] = []
    all_closed_pos: list[dict[str, Any]] = []

    snap_env = str(snapshot.get("env") or "paper").strip().lower()
    raw_bots = [b for b in (snapshot.get("bots") or []) if isinstance(b, dict)]
    if snap_env == "live" and str(summary.get("scope") or "") == "micro_live_only":
        scoped_bots = [
            b for b in raw_bots if str(b.get("execution_mode") or "").strip().upper() in ("MICRO_LIVE", "LIVE")
        ]
        if not scoped_bots:
            scoped_bots = raw_bots
    else:
        scoped_bots = raw_bots

    scoped_ids = {str(b.get("id") or "") for b in scoped_bots}
    snap_events = [
        ev for ev in (snapshot.get("events") or []) if str(ev.get("bot_id") or "") in scoped_ids
    ]
    for bot in scoped_bots:
        for p in bot.get("open_positions") or []:
            dt = parse_iso_utc(p.get("opened_at"))
            if dt is not None and dt <= now_utc:
                open_holds.append((dt, _safe_float(p.get("unrealized_pnl_usd"))))
        b_buys, b_closes, b_closed = _extract_bot_trade_records(bot, now_utc, fallback_events=snap_events)
        all_buys.extend(b_buys)
        all_closes.extend(b_closes)
        all_closed_pos.extend(b_closed)

    open_holds.sort(key=lambda x: x[0])
    all_buys.sort(key=lambda x: x["dt"])
    all_closes.sort(key=lambda x: x["dt"])
    all_closed_pos.sort(key=lambda x: x["dt"])

    analytics = snapshot.get("analytics") or {}
    effective_mtm_history = (
        mtm_history if mtm_history is not None else list(analytics.get("mtm_history") or [])
    )
    return _build_history_core(
        entity_id="portfolio",
        env=snap_env,
        initial_balance_usd=init_bal,
        current_realized_pnl_usd=curr_realized,
        current_mtm_pnl_usd=curr_mtm,
        open_holds=open_holds,
        buys=all_buys,
        closes=all_closes,
        closed_pos_records=all_closed_pos,
        daily_pnl_series=list(analytics.get("pnl_series") or []),
        daily_activity_rows=list(analytics.get("daily_activity") or []),
        mtm_history=effective_mtm_history,
        now_utc=now_utc,
        period=norm_period,
        tz_name=tz_name,
    )
