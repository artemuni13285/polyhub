"""Strictly Read-Only Python fact aggregator for PolyHub AI Analyst.

ALL financial math (equity, realized/unrealized PnL, 24h/7d/all-time windows, city/horizon
calibration, whale slippage/winrate, filter funnels) is computed strictly in Python so the LLM
never invents or estimates numbers.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .whale_rating import compute_whale_rating

MIN_SAMPLE_SIZE = 15


def _sf(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _si(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _r2(val: float) -> float:
    return round(float(val), 2)


def _r4(val: float) -> float:
    return round(float(val), 4)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T23:59:59+00:00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _open_sqlite_ro(db_path: str) -> sqlite3.Connection | None:
    if not db_path or not os.path.exists(db_path):
        return None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 3000;")
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _get_tables(conn: sqlite3.Connection) -> set[str]:
    return {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def _enrich_db_extras(db_paths: dict[str, str]) -> dict[str, Any]:
    """Read granular analytics directly from :ro SQLite DBs (slippage, weather calibration, skips, feeds)."""
    extras: dict[str, Any] = {
        "copy_whale_slippage": {},
        "weather_city_stats": [],
        "weather_horizon_stats": [],
        "weather_calibration": {},
        "crypto_skips": {},
        "crypto_feed": {},
        "sport_skips": {},
        "sport_feed": {},
        "arb_skips": {},
        "arb_feed": {},
        "arb_pairs_stats": {},
        "bonds_skips": {},
        "bonds_feed": {},
        "bonds_verifications_stats": {},
        "trackers_skips": {},
        "trackers_feed": {},
        "trackers_live_events": [],
        "maker_skips": {},
        "maker_feed": {},
        "maker_markets": [],
        "buys_by_window": {"24h": 0, "7d": 0, "all": 0},
    }
    now_utc = datetime.now(timezone.utc)
    cut_24h = now_utc - timedelta(hours=24)
    cut_7d = now_utc - timedelta(days=7)

    # 1. poly_copy / live_poly_copy: whale slippage + BUY counts
    copy_db_path = db_paths.get("poly_copy") or db_paths.get("live_poly_copy") or ""
    copy_conn = _open_sqlite_ro(copy_db_path)
    if copy_conn is not None:
        try:
            tbls = _get_tables(copy_conn)
            labels: dict[str, str] = {}
            if "tracked_wallets" in tbls:
                for r in copy_conn.execute("SELECT LOWER(address) AS a, label FROM tracked_wallets").fetchall():
                    labels[str(r["a"])] = str(r["label"] or r["a"][:10])
            if "trades_log" in tbls:
                for r in copy_conn.execute(
                    """
                    SELECT LOWER(COALESCE(source_wallet, '')) AS w,
                           SUM(CASE WHEN action = 'BUY' THEN 1 ELSE 0 END) AS buys,
                           SUM(CASE WHEN action = 'SKIP_SLIPPAGE' THEN 1 ELSE 0 END) AS skip_slip,
                           AVG(CASE WHEN action = 'BUY' THEN slippage_pct END) AS avg_slip,
                           MAX(CASE WHEN action = 'BUY' THEN slippage_pct END) AS max_slip
                      FROM trades_log
                     WHERE source_wallet IS NOT NULL AND source_wallet != ''
                     GROUP BY LOWER(source_wallet)
                    """
                ).fetchall():
                    wa = str(r["w"])
                    extras["copy_whale_slippage"][wa] = {
                        "label": labels.get(wa, wa[:10]),
                        "buys": _si(r["buys"]),
                        "skip_slippage": _si(r["skip_slip"]),
                        "avg_slippage_pct": _r2(_sf(r["avg_slip"])) if r["avg_slip"] is not None else None,
                        "max_slippage_pct": _r2(_sf(r["max_slip"])) if r["max_slip"] is not None else None,
                    }
                for r in copy_conn.execute("SELECT timestamp FROM trades_log WHERE action = 'BUY'").fetchall():
                    dt = _parse_iso_utc(r["timestamp"])
                    extras["buys_by_window"]["all"] += 1
                    if dt and dt >= cut_7d:
                        extras["buys_by_window"]["7d"] += 1
                    if dt and dt >= cut_24h:
                        extras["buys_by_window"]["24h"] += 1
        except Exception:
            pass
        finally:
            copy_conn.close()

    # 2. poly_weather / live_poly_weather: city & horizon calibration (model_prob vs actual winrate)
    weather_db_path = db_paths.get("poly_weather") or db_paths.get("live_poly_weather") or ""
    w_conn = _open_sqlite_ro(weather_db_path)
    if w_conn is not None:
        try:
            tbls = _get_tables(w_conn)
            if "trades_log" in tbls:
                for r in w_conn.execute("SELECT timestamp FROM trades_log WHERE action = 'BUY'").fetchall():
                    dt = _parse_iso_utc(r["timestamp"])
                    extras["buys_by_window"]["all"] += 1
                    if dt and dt >= cut_7d:
                        extras["buys_by_window"]["7d"] += 1
                    if dt and dt >= cut_24h:
                        extras["buys_by_window"]["24h"] += 1
            if "positions" in tbls:
                pnl_by_token: dict[str, float] = defaultdict(float)
                if "trades_log" in tbls:
                    for tr in w_conn.execute(
                        "SELECT token_id, COALESCE(pnl_usd, 0.0) AS p FROM trades_log WHERE action IN ('RESOLVE','SELL','TAKE_PROFIT')"
                    ).fetchall():
                        pnl_by_token[str(tr["token_id"] or "")] += _sf(tr["p"])

                city_agg: dict[str, dict[str, Any]] = {}
                hor_agg: dict[int, dict[str, Any]] = {}
                all_probs: list[float] = []
                all_wins = 0
                all_closed = 0

                for r in w_conn.execute(
                    "SELECT city, horizon_days, model_prob, cost_usd, status, token_id FROM positions"
                ).fetchall():
                    city = str(r["city"] or "Unknown").strip()
                    h = _si(r["horizon_days"], 0)
                    mp = _sf(r["model_prob"], 0.0)
                    st = str(r["status"] or "").upper()
                    tid = str(r["token_id"] or "")

                    ca = city_agg.setdefault(
                        city,
                        {"city": city, "open": 0, "closed": 0, "wins": 0, "losses": 0, "realized_pnl_usd": 0.0, "_probs": []},
                    )
                    ha = hor_agg.setdefault(
                        h,
                        {"horizon": f"+{h}d", "open": 0, "closed": 0, "wins": 0, "losses": 0, "realized_pnl_usd": 0.0, "_probs": []},
                    )
                    if st == "OPEN":
                        ca["open"] += 1
                        ha["open"] += 1
                    else:
                        pnl = pnl_by_token.get(tid, 0.0)
                        is_win = pnl > 0.005
                        ca["closed"] += 1
                        ha["closed"] += 1
                        ca["realized_pnl_usd"] += pnl
                        ha["realized_pnl_usd"] += pnl
                        if is_win:
                            ca["wins"] += 1
                            ha["wins"] += 1
                            all_wins += 1
                        elif pnl < -0.005:
                            ca["losses"] += 1
                            ha["losses"] += 1
                        all_closed += 1
                        if 0.0 < mp <= 1.0:
                            ca["_probs"].append(mp)
                            ha["_probs"].append(mp)
                            all_probs.append(mp)

                def _finalize(d: dict[str, Any]) -> dict[str, Any]:
                    probs = d.pop("_probs")
                    cl = d["closed"]
                    d["realized_pnl_usd"] = _r2(d["realized_pnl_usd"])
                    d["winrate_pct"] = _r2((d["wins"] / cl) * 100.0) if cl > 0 else None
                    d["avg_model_prob_pct"] = _r2((sum(probs) / len(probs)) * 100.0) if probs else None
                    if d["winrate_pct"] is not None and d["avg_model_prob_pct"] is not None:
                        d["calibration_gap_pct"] = _r2(d["winrate_pct"] - d["avg_model_prob_pct"])
                    else:
                        d["calibration_gap_pct"] = None
                    d["sample_sufficient"] = cl >= MIN_SAMPLE_SIZE
                    return d

                extras["weather_city_stats"] = sorted(
                    [_finalize(v) for v in city_agg.values()],
                    key=lambda x: (x["realized_pnl_usd"], -x["closed"]),
                )
                extras["weather_horizon_stats"] = [
                    _finalize(hor_agg[k]) for k in sorted(hor_agg.keys())
                ]
                extras["weather_calibration"] = {
                    "closed_trades": all_closed,
                    "wins": all_wins,
                    "actual_winrate_pct": _r2((all_wins / all_closed) * 100.0) if all_closed > 0 else None,
                    "avg_model_prob_pct": _r2((sum(all_probs) / len(all_probs)) * 100.0) if all_probs else None,
                    "sample_sufficient": all_closed >= MIN_SAMPLE_SIZE,
                }
        except Exception:
            pass
        finally:
            w_conn.close()

    # 3. poly_crypto / live_poly_crypto & poly_sport / live_poly_sport: skip funnels & feed status
    for bot_keys, skip_key, feed_key in (
        (("poly_crypto", "live_poly_crypto"), "crypto_skips", "crypto_feed"),
        (("poly_sport", "live_poly_sport"), "sport_skips", "sport_feed"),
    ):
        db_p = next((db_paths.get(k, "") for k in bot_keys if db_paths.get(k)), "")
        conn = _open_sqlite_ro(db_p)
        if conn is None:
            continue
        try:
            tbls = _get_tables(conn)
            if "trades_log" in tbls:
                skips: dict[str, int] = {}
                for r in conn.execute(
                    "SELECT action, COUNT(*) AS cnt FROM trades_log WHERE action LIKE 'SKIP_%' GROUP BY action ORDER BY cnt DESC LIMIT 12"
                ).fetchall():
                    skips[str(r["action"])] = _si(r["cnt"])
                extras[skip_key] = skips
                for r in conn.execute("SELECT timestamp FROM trades_log WHERE action = 'BUY'").fetchall():
                    dt = _parse_iso_utc(r["timestamp"])
                    extras["buys_by_window"]["all"] += 1
                    if dt and dt >= cut_7d:
                        extras["buys_by_window"]["7d"] += 1
                    if dt and dt >= cut_24h:
                        extras["buys_by_window"]["24h"] += 1
            if "bot_meta" in tbls:
                meta = {
                    str(r["meta_key"]): str(r["meta_value"])
                    for r in conn.execute("SELECT meta_key, meta_value FROM bot_meta").fetchall()
                }
                if "last_scan_summary_json" in meta:
                    try:
                        extras[feed_key] = json.loads(meta["last_scan_summary_json"])
                    except Exception:
                        pass
                elif "last_scan_at" in meta:
                    extras[feed_key] = {"last_scan_at": meta["last_scan_at"]}
        except Exception:
            pass
        finally:
            conn.close()

    # 4. poly_arb: skip funnel (skipped_signals), arb_pairs stats, scan summary & buys
    arb_db_path = db_paths.get("poly_arb") or ""
    arb_conn = _open_sqlite_ro(arb_db_path)
    if arb_conn is not None:
        try:
            tbls = _get_tables(arb_conn)
            if "skipped_signals" in tbls:
                skips_a: dict[str, int] = {}
                for r in arb_conn.execute(
                    "SELECT reason, COUNT(*) AS cnt FROM skipped_signals GROUP BY reason ORDER BY cnt DESC LIMIT 12"
                ).fetchall():
                    skips_a[str(r["reason"])] = _si(r["cnt"])
                extras["arb_skips"] = skips_a
            if "trades_log" in tbls:
                for r in arb_conn.execute("SELECT timestamp FROM trades_log WHERE action = 'BUY'").fetchall():
                    dt = _parse_iso_utc(r["timestamp"])
                    extras["buys_by_window"]["all"] += 1
                    if dt and dt >= cut_7d:
                        extras["buys_by_window"]["7d"] += 1
                    if dt and dt >= cut_24h:
                        extras["buys_by_window"]["24h"] += 1
            if "arb_pairs" in tbls:
                pr = arb_conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN strict_entailment = 1 AND same_oracle = 1 AND confidence >= 0.95 AND active = 1 THEN 1 ELSE 0 END) AS confirmed_active,
                        SUM(CASE WHEN strict_entailment = 0 OR same_oracle = 0 OR confidence < 0.95 THEN 1 ELSE 0 END) AS rejected_total
                      FROM arb_pairs
                    """
                ).fetchone()
                if pr:
                    extras["arb_pairs_stats"] = {
                        "total": _si(pr["total"]),
                        "confirmed_active": _si(pr["confirmed_active"]),
                        "rejected_total": _si(pr["rejected_total"]),
                    }
            if "bot_meta" in tbls:
                meta = {
                    str(r["meta_key"]): str(r["meta_value"])
                    for r in arb_conn.execute("SELECT meta_key, meta_value FROM bot_meta").fetchall()
                }
                if "last_scan_summary_json" in meta:
                    try:
                        extras["arb_feed"] = json.loads(meta["last_scan_summary_json"])
                    except Exception:
                        pass
                elif "last_scan_at" in meta:
                    extras["arb_feed"] = {"last_scan_at": meta["last_scan_at"]}
        except Exception:
            pass
        finally:
            arb_conn.close()

    # 5. poly_bonds: skip funnel, bond_verifications stats, scan summary & buys
    bonds_db_path = db_paths.get("poly_bonds") or ""
    bonds_conn = _open_sqlite_ro(bonds_db_path)
    if bonds_conn is not None:
        try:
            tbls = _get_tables(bonds_conn)
            if "skipped_signals" in tbls:
                skips_b: dict[str, int] = {}
                for r in bonds_conn.execute(
                    "SELECT reason, COUNT(*) AS cnt FROM skipped_signals GROUP BY reason ORDER BY cnt DESC LIMIT 12"
                ).fetchall():
                    skips_b[str(r["reason"])] = _si(r["cnt"])
                extras["bonds_skips"] = skips_b
            if "trades_log" in tbls:
                for r in bonds_conn.execute("SELECT timestamp FROM trades_log WHERE action = 'BUY'").fetchall():
                    dt = _parse_iso_utc(r["timestamp"])
                    extras["buys_by_window"]["all"] += 1
                    if dt and dt >= cut_7d:
                        extras["buys_by_window"]["7d"] += 1
                    if dt and dt >= cut_24h:
                        extras["buys_by_window"]["24h"] += 1
            if "bond_verifications" in tbls:
                vr = bonds_conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN fact_confirmed = 1 AND UPPER(dispute_risk) = 'LOW' AND confidence >= 0.98 THEN 1 ELSE 0 END) AS approved,
                        SUM(CASE WHEN UPPER(dispute_risk) = 'HIGH' THEN 1 ELSE 0 END) AS high_risk,
                        SUM(CASE WHEN fact_confirmed = 0 THEN 1 ELSE 0 END) AS not_confirmed
                      FROM bond_verifications
                    """
                ).fetchone()
                if vr:
                    extras["bonds_verifications_stats"] = {
                        "total": _si(vr["total"]),
                        "approved": _si(vr["approved"]),
                        "high_risk": _si(vr["high_risk"]),
                        "not_confirmed": _si(vr["not_confirmed"]),
                    }
            if "bot_meta" in tbls:
                meta = {
                    str(r["meta_key"]): str(r["meta_value"])
                    for r in bonds_conn.execute("SELECT meta_key, meta_value FROM bot_meta").fetchall()
                }
                if "last_scan_summary_json" in meta:
                    try:
                        extras["bonds_feed"] = json.loads(meta["last_scan_summary_json"])
                    except Exception:
                        pass
                elif "last_scan_at" in meta:
                    extras["bonds_feed"] = {"last_scan_at": meta["last_scan_at"]}
        except Exception:
            pass
        finally:
            bonds_conn.close()

    # 6. poly_trackers: skip funnel, latest tracker_snapshots, scan summary & buys
    tr_db_path = db_paths.get("poly_trackers") or ""
    tr_conn = _open_sqlite_ro(tr_db_path)
    if tr_conn is not None:
        try:
            tbls = _get_tables(tr_conn)
            if "skipped_signals" in tbls:
                skips_t: dict[str, int] = {}
                for r in tr_conn.execute(
                    "SELECT reason, COUNT(*) AS cnt FROM skipped_signals GROUP BY reason ORDER BY cnt DESC LIMIT 12"
                ).fetchall():
                    skips_t[str(r["reason"])] = _si(r["cnt"])
                extras["trackers_skips"] = skips_t
            if "trades_log" in tbls:
                for r in tr_conn.execute("SELECT timestamp FROM trades_log WHERE action = 'BUY'").fetchall():
                    dt = _parse_iso_utc(r["timestamp"])
                    extras["buys_by_window"]["all"] += 1
                    if dt and dt >= cut_7d:
                        extras["buys_by_window"]["7d"] += 1
                    if dt and dt >= cut_24h:
                        extras["buys_by_window"]["24h"] += 1
            if "tracker_snapshots" in tbls:
                live_ev: list[dict[str, Any]] = []
                for sr in tr_conn.execute(
                    """
                    SELECT ts.event_slug, ts.tracker_key, ts.current_count, ts.hours_remaining,
                           ts.proj_mean, ts.proj_std, ts.dispersion_k, ts.best_edge, ts.best_bucket_label, ts.best_side
                      FROM tracker_snapshots ts
                      INNER JOIN (
                          SELECT event_slug, MAX(id) AS max_id FROM tracker_snapshots GROUP BY event_slug
                      ) latest ON ts.id = latest.max_id
                     ORDER BY ts.hours_remaining ASC
                     LIMIT 12
                    """
                ).fetchall():
                    live_ev.append(
                        {
                            "event_slug": str(sr["event_slug"]),
                            "tracker_key": str(sr["tracker_key"]),
                            "current_count": _si(sr["current_count"]),
                            "hours_remaining": _r2(_sf(sr["hours_remaining"])),
                            "proj_mean": _r2(_sf(sr["proj_mean"])),
                            "proj_std": _r2(_sf(sr["proj_std"])),
                            "dispersion_k": _r2(_sf(sr["dispersion_k"])),
                            "best_edge": _r2(_sf(sr["best_edge"]) * 100.0) if sr["best_edge"] is not None else None,
                            "best_bucket": sr["best_bucket_label"],
                            "best_side": sr["best_side"],
                        }
                    )
                extras["trackers_live_events"] = live_ev
            if "bot_meta" in tbls:
                meta = {
                    str(r["meta_key"]): str(r["meta_value"])
                    for r in tr_conn.execute("SELECT meta_key, meta_value FROM bot_meta").fetchall()
                }
                if "last_scan_summary_json" in meta:
                    try:
                        extras["trackers_feed"] = json.loads(meta["last_scan_summary_json"])
                    except Exception:
                        pass
                elif "last_scan_at" in meta:
                    extras["trackers_feed"] = {"last_scan_at": meta["last_scan_at"]}
        except Exception:
            pass
        finally:
            tr_conn.close()

    # 7. poly_maker: active 5 slots, reward ticks & skip funnel
    mk_db_path = db_paths.get("poly_maker") or ""
    mk_conn = _open_sqlite_ro(mk_db_path)
    if mk_conn is not None:
        try:
            tbls = _get_tables(mk_conn)
            if "skipped_signals" in tbls:
                skips_m: dict[str, int] = {}
                for r in mk_conn.execute(
                    "SELECT reason, COUNT(*) AS cnt FROM skipped_signals GROUP BY reason ORDER BY cnt DESC LIMIT 12"
                ).fetchall():
                    skips_m[str(r["reason"])] = _si(r["cnt"])
                extras["maker_skips"] = skips_m
            if "maker_markets" in tbls:
                mk_rows: list[dict[str, Any]] = []
                for r in mk_conn.execute(
                    "SELECT slot_index, tier, question, midpoint, our_yes_shares, our_no_shares, rewards_min_size, est_daily_reward_usd, status FROM maker_markets ORDER BY slot_index ASC LIMIT 10"
                ).fetchall():
                    mk_rows.append(
                        {
                            "slot": _si(r["slot_index"]),
                            "tier": str(r["tier"]),
                            "question": str(r["question"])[:64],
                            "midpoint": _r2(_sf(r["midpoint"])),
                            "shares": f"{_si(r['our_yes_shares'])}/{_si(r['our_no_shares'])}",
                            "min_size": _si(r["rewards_min_size"]),
                            "est_daily_usd": _r2(_sf(r["est_daily_reward_usd"])),
                            "status": str(r["status"]),
                        }
                    )
                extras["maker_markets"] = mk_rows
            if "bot_meta" in tbls:
                meta = {
                    str(r["meta_key"]): str(r["meta_value"])
                    for r in mk_conn.execute("SELECT meta_key, meta_value FROM bot_meta").fetchall()
                }
                if "last_tick_summary_json" in meta:
                    try:
                        extras["maker_feed"] = json.loads(meta["last_tick_summary_json"])
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            mk_conn.close()

    return extras


def _window_stats(closed_items: list[dict[str, Any]], now_utc: datetime, hours: float | None) -> dict[str, Any]:
    cutoff = (now_utc - timedelta(hours=hours)) if hours is not None else None
    count = 0
    wins = 0
    losses = 0
    pnl = 0.0
    turnover = 0.0
    for item in closed_items:
        dt = _parse_iso_utc(item.get("closed_at"))
        if cutoff is not None and (dt is None or dt < cutoff):
            continue
        p = _sf(item.get("realized_pnl_usd"))
        c = _sf(item.get("entry_cost_usd") or item.get("cost_usd"))
        count += 1
        pnl += p
        turnover += c
        if p > 0.005:
            wins += 1
        elif p < -0.005:
            losses += 1
    return {
        "closed_trades": count,
        "wins": wins,
        "losses": losses,
        "winrate_pct": _r2((wins / count) * 100.0) if count > 0 else None,
        "realized_pnl_usd": _r2(pnl),
        "closed_turnover_usd": _r2(turnover),
        "roi_on_turnover_pct": _r2((pnl / turnover) * 100.0) if turnover > 0 else None,
    }


def _parse_hidden_bots(raw: Iterable[str] | str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    items = raw.split(",") if isinstance(raw, str) else [str(x) for x in raw]
    return frozenset(tok.strip().lower() for tok in items if str(tok).strip())


def _is_bot_hidden(bot_or_id: dict[str, Any] | str | None, hidden: frozenset[str]) -> bool:
    if not hidden or not bot_or_id:
        return False
    if isinstance(bot_or_id, dict):
        bid = str(bot_or_id.get("id") or "").strip().lower()
        mtype = str(bot_or_id.get("module_type") or "").strip().lower()
    else:
        bid = str(bot_or_id).strip().lower()
        mtype = ""
    base_id = bid[5:] if bid.startswith("live_") else bid
    return bool(
        (bid and bid in hidden)
        or (mtype and mtype in hidden)
        or (base_id and base_id in hidden)
    )


def build_facts_from_snapshot(
    snapshot: dict[str, Any],
    *,
    db_paths: dict[str, str] | None = None,
    now_utc: datetime | None = None,
    hidden_bots: Iterable[str] | str | None = None,
) -> dict[str, Any]:
    """Build exact, LLM-ready read-only facts JSON from a hub_collector.py snapshot."""
    now = now_utc or datetime.now(timezone.utc)
    hidden_set = _parse_hidden_bots(hidden_bots)
    raw_bots = [b for b in (snapshot.get("bots") or []) if isinstance(b, dict)]
    bots = [b for b in raw_bots if not _is_bot_hidden(b, hidden_set)]
    filtered_any = len(bots) != len(raw_bots)
    summary = {} if filtered_any else (snapshot.get("summary") or {})

    resolved_dbs: dict[str, str] = {
        k: v for k, v in (db_paths or {}).items() if not _is_bot_hidden(k, hidden_set)
    }
    for b in bots:
        bid = str(b.get("id") or "")
        if bid and bid not in resolved_dbs and b.get("db_path"):
            resolved_dbs[bid] = str(b["db_path"])
    extras = _enrich_db_extras(resolved_dbs)

    all_closed: list[dict[str, Any]] = []
    all_open: list[dict[str, Any]] = []
    strategies_summary: list[dict[str, Any]] = []

    copy_whales: list[dict[str, Any]] = []
    crypto_detail: dict[str, Any] = {}
    sport_detail: dict[str, Any] = {}
    arb_detail: dict[str, Any] = {}
    bonds_detail: dict[str, Any] = {}
    trackers_detail: dict[str, Any] = {}
    maker_detail: dict[str, Any] = {}
    weather_detail: dict[str, Any] = {}
    present_types: set[str] = set()

    for b in bots:
        bid = str(b.get("id") or "")
        bname = str(b.get("name") or bid)
        m = b.get("metrics") or {}
        st = b.get("state") or {}
        det = b.get("details") or {}

        b_closed_raw = b.get("closed_positions") or []
        b_open_raw = b.get("open_positions") or []

        b_closed_norm: list[dict[str, Any]] = []
        for c in b_closed_raw:
            entry_cost = _sf(c.get("entry_cost_usd") or c.get("cost_usd"))
            realized = _sf(c.get("realized_pnl_usd"))
            payout = _sf(c.get("payout_usd"), entry_cost + realized)
            item = {
                "bot_id": bid,
                "bot_name": bname,
                "market": str(c.get("market_label") or c.get("market_question") or c.get("question") or "-")[:90],
                "outcome": str(c.get("outcome") or c.get("side") or ""),
                "entry_cost_usd": _r2(entry_cost),
                "payout_usd": _r2(payout),
                "realized_pnl_usd": _r2(realized),
                "roi_pct": _r2((realized / entry_cost) * 100.0) if entry_cost > 0 else None,
                "status": str(c.get("close_status") or c.get("status") or "CLOSED"),
                "closed_at": c.get("closed_at") or "",
                "city": c.get("city") or None,
                "horizon_days": c.get("horizon_days"),
                "whale": c.get("source_wallet_label") or None,
                "sport": c.get("sport") or None,
                "asset": c.get("asset") or None,
            }
            b_closed_norm.append(item)
            all_closed.append(item)

        for op in b_open_raw:
            cost = _sf(op.get("cost_usd"))
            mtm_val = _sf(op.get("mtm_value_usd"), cost)
            unreal = _sf(op.get("unrealized_pnl_usd"), mtm_val - cost)
            all_open.append(
                {
                    "bot_id": bid,
                    "bot_name": bname,
                    "market": str(op.get("market_label") or op.get("market_question") or op.get("question") or "-")[:90],
                    "outcome": str(op.get("outcome") or op.get("side") or ""),
                    "cost_usd": _r2(cost),
                    "mtm_value_usd": _r2(mtm_val),
                    "unrealized_pnl_usd": _r2(unreal),
                    "unrealized_pnl_pct": _r2((unreal / cost) * 100.0) if cost > 0 else 0.0,
                    "city": op.get("city") or None,
                    "whale": op.get("source_wallet_label") or None,
                    "sport": op.get("sport") or None,
                    "asset": op.get("asset") or None,
                }
            )

        w_all = _window_stats(b_closed_norm, now, None)
        w_24h = _window_stats(b_closed_norm, now, 24.0)
        w_7d = _window_stats(b_closed_norm, now, 168.0)

        init_bal = _sf(m.get("initial_balance_usd"), 2000.0)
        realized_pnl = _sf(m.get("realized_pnl_usd"))
        unreal_pnl = _sf(m.get("unrealized_pnl_usd"))
        mtm_eq = _sf(m.get("mtm_equity_usd"), init_bal + realized_pnl + unreal_pnl)

        strategies_summary.append(
            {
                "id": bid,
                "name": bname,
                "is_active": bool(st.get("is_active", False)),
                "pause_reason": st.get("pause_reason"),
                "initial_deposit_usd": _r2(init_bal),
                "current_mtm_equity_usd": _r2(mtm_eq),
                "cash_usd": _r2(_sf(m.get("cash_usd"))),
                "open_cost_usd": _r2(_sf(m.get("open_cost_usd"))),
                "open_mtm_value_usd": _r2(_sf(m.get("open_mtm_value_usd"))),
                "realized_pnl_usd": _r2(realized_pnl),
                "unrealized_pnl_usd": _r2(unreal_pnl),
                "total_pnl_usd": _r2(realized_pnl + unreal_pnl),
                "total_pnl_pct": _r2(((realized_pnl + unreal_pnl) / init_bal) * 100.0) if init_bal > 0 else 0.0,
                "open_positions_count": _si(m.get("open_positions_count")),
                "closed_positions_count": w_all["closed_trades"],
                "winrate_pct": w_all["winrate_pct"],
                "sample_sufficient": w_all["closed_trades"] >= MIN_SAMPLE_SIZE,
                "pnl_24h_closed_usd": w_24h["realized_pnl_usd"],
                "closed_24h_count": w_24h["closed_trades"],
                "pnl_7d_closed_usd": w_7d["realized_pnl_usd"],
                "closed_7d_count": w_7d["closed_trades"],
            }
        )

        mtype = str(b.get("module_type") or "")
        if bid in ("poly_copy", "live_poly_copy") or mtype == "poly_copy":
            present_types.add("poly_copy")
            slip_map = extras["copy_whale_slippage"]
            for w in det.get("wallets") or []:
                addr = str(w.get("address") or w.get("wallet") or "").lower()
                wins = _si(w.get("wins"))
                losses = _si(w.get("losses"))
                cl = _si(w.get("closed_positions_count") or w.get("closed_count") or w.get("closed_trades") or (wins + losses))
                if cl == 0 and (wins + losses) > 0:
                    cl = wins + losses
                closed_markets = _si(w.get("closed_markets"), cl)
                sl = slip_map.get(addr, {})
                buys_n = _si(w.get("buys"), _si(sl.get("buys")))
                skip_slip = _si(w.get("skip_slippage"), _si(sl.get("skip_slippage")))
                realized_w = _sf(w.get("realized_pnl_usd"), _sf(w.get("realized_pnl")))
                unreal_w = _sf(w.get("unrealized_pnl_usd"), _sf(w.get("unrealized_pnl")))
                closed_turn = _sf(w.get("closed_turnover_usd"))
                avg_slip = w.get("avg_buy_slippage_pct")
                if avg_slip is None:
                    avg_slip = sl.get("avg_slippage_pct")

                if w.get("whale_score") is not None and w.get("whale_tier"):
                    whale_score = _r2(_sf(w.get("whale_score")))
                    whale_tier = str(w.get("whale_tier"))
                    whale_tier_ru = str(w.get("whale_tier_label_ru") or whale_tier)
                    adj_wr = _r2(_sf(w.get("adjusted_win_rate_pct")))
                    roi_pct = w.get("roi_pct")
                    sample_w = _r2(_sf(w.get("sample_weight")))
                    skip_share = _r2(_sf(w.get("skip_slippage_share_pct")))
                else:
                    rating = compute_whale_rating(
                        closed_markets=closed_markets,
                        buys=buys_n,
                        wins=wins,
                        losses=losses,
                        closed_turnover_usd=closed_turn,
                        realized_pnl_usd=realized_w,
                        avg_buy_slippage_pct=float(avg_slip) if avg_slip is not None else None,
                        skip_slippage=skip_slip,
                    )
                    whale_score = rating["whale_score"]
                    whale_tier = rating["whale_tier"]
                    whale_tier_ru = rating["whale_tier_label_ru"]
                    adj_wr = rating["adjusted_win_rate_pct"]
                    roi_pct = rating["roi_pct"]
                    sample_w = rating["sample_weight"]
                    skip_share = rating["skip_slippage_share_pct"]

                copy_whales.append(
                    {
                        "label": str(w.get("label") or sl.get("label") or addr[:10]),
                        "is_active": bool(w.get("is_active", True)),
                        "whale_score": whale_score,
                        "whale_tier": whale_tier,
                        "whale_tier_label": whale_tier_ru,
                        "sample_weight": sample_w,
                        "closed_markets": closed_markets,
                        "unique_markets": _si(w.get("unique_markets"), closed_markets),
                        "buys": buys_n,
                        "closed_trades": cl,
                        "open_positions": _si(w.get("open_positions_count")),
                        "wins": wins,
                        "losses": losses,
                        "winrate_pct": _r2((wins / (wins + losses)) * 100.0) if (wins + losses) > 0 else None,
                        "adjusted_winrate_pct": adj_wr,
                        "closed_turnover_usd": _r2(closed_turn),
                        "roi_pct": _r2(_sf(roi_pct)) if roi_pct is not None else None,
                        "realized_pnl_usd": _r2(realized_w),
                        "unrealized_pnl_usd": _r2(unreal_w),
                        "total_pnl_usd": _r2(realized_w + unreal_w),
                        "avg_slippage_pct": _r2(_sf(avg_slip)) if avg_slip is not None else None,
                        "skip_slippage": skip_slip,
                        "skip_slippage_share_pct": skip_share,
                        "sample_sufficient": closed_markets >= 8,
                    }
                )
            copy_whales.sort(
                key=lambda x: (x["whale_score"], x["realized_pnl_usd"], x["closed_markets"]),
                reverse=True,
            )

        elif bid in ("poly_weather", "live_poly_weather") or mtype == "poly_weather":
            present_types.add("poly_weather")
            weather_detail = {
                "calibration": extras["weather_calibration"],
                "by_horizon": extras["weather_horizon_stats"],
                "by_city": extras["weather_city_stats"],
            }

        elif bid in ("poly_crypto", "live_poly_crypto") or mtype == "poly_crypto":
            present_types.add("poly_crypto")
            skips = extras["crypto_skips"] or {
                str(s.get("action")): _si(s.get("count"))
                for s in (det.get("skip_summary") or [])
                if isinstance(s, dict)
            }
            crypto_detail = {
                "open_positions_count": _si(m.get("open_positions_count")),
                "closed_positions_count": w_all["closed_trades"],
                "feed_status": extras["crypto_feed"] or {"last_scan_at": det.get("last_scan_at")},
                "skip_funnel": skips,
            }

        elif bid in ("poly_bonds",) or mtype == "poly_bonds":
            present_types.add("poly_bonds")
            skips = extras["bonds_skips"] or {
                str(s.get("action")): _si(s.get("count"))
                for s in (det.get("skip_summary") or [])
                if isinstance(s, dict)
            }
            feed = extras["bonds_feed"] or det.get("last_scan_summary") or {}
            v_stats = extras["bonds_verifications_stats"] or det.get("bond_verifications_stats") or {}
            bonds_detail = {
                "open_positions_count": _si(m.get("open_positions_count")),
                "closed_positions_count": w_all["closed_trades"],
                "verifications_stats": v_stats,
                "scan_status": {
                    "status": feed.get("status"),
                    "markets_scanned": feed.get("markets_scanned"),
                    "prefilter_candidates": feed.get("prefilter_candidates"),
                    "book_passed_candidates": feed.get("book_passed_candidates"),
                    "verifications_approved": feed.get("verifications_approved"),
                    "window_closed_recheck": feed.get("window_closed_recheck"),
                    "dispute_stops": feed.get("dispute_stops"),
                    "vertex_verifications_today": feed.get("vertex_verifications_today"),
                    "scanned_at": feed.get("scanned_at"),
                },
                "skip_funnel": skips,
            }

        elif bid in ("poly_sport", "live_poly_sport") or mtype == "poly_sport":
            present_types.add("poly_sport")
            skips = extras["sport_skips"] or {
                str(s.get("action")): _si(s.get("count"))
                for s in (det.get("skip_summary") or [])
                if isinstance(s, dict)
            }
            feed = extras["sport_feed"] or det.get("last_scan_summary") or {}
            sport_detail = {
                "open_positions_count": _si(m.get("open_positions_count")),
                "closed_positions_count": w_all["closed_trades"],
                "feed_status": {
                    "mode": feed.get("mode"),
                    "provider_used": feed.get("provider_used"),
                    "provider_status": feed.get("provider_status"),
                    "sharp_events_count": feed.get("sharp_events_count"),
                    "poly_matches_parsed": feed.get("poly_matches_parsed"),
                    "matched_events_count": feed.get("matched_events_count"),
                    "scanned_at": feed.get("scanned_at"),
                },
                "skip_funnel": skips or (feed.get("skip_counts") or {}),
            }

        elif bid in ("poly_arb",) or mtype == "poly_arb":
            present_types.add("poly_arb")
            skips = extras["arb_skips"] or {
                str(s.get("action")): _si(s.get("count"))
                for s in (det.get("skip_summary") or [])
                if isinstance(s, dict)
            }
            feed = extras["arb_feed"] or det.get("last_scan_summary") or {}
            pairs_stats = extras["arb_pairs_stats"] or det.get("arb_pairs_stats") or {}
            arb_detail = {
                "open_positions_count": _si(m.get("open_positions_count")),
                "closed_positions_count": w_all["closed_trades"],
                "pairs_stats": pairs_stats,
                "scan_status": {
                    "status": feed.get("status"),
                    "events_scanned": feed.get("events_scanned"),
                    "negrisk_valid_complete": feed.get("negrisk_valid_complete"),
                    "pairs_confirmed_active": feed.get("pairs_confirmed_active"),
                    "window_closed_recheck": feed.get("window_closed_recheck"),
                    "vertex_calls_today": feed.get("vertex_calls_today"),
                    "scanned_at": feed.get("scanned_at"),
                },
                "skip_funnel": skips,
            }

        elif bid in ("poly_bonds",) or mtype == "poly_bonds":
            present_types.add("poly_bonds")
            skips = extras["bonds_skips"] or {
                str(s.get("action")): _si(s.get("count"))
                for s in (det.get("skip_summary") or [])
                if isinstance(s, dict)
            }
            feed = extras["bonds_feed"] or det.get("last_scan_summary") or {}
            v_stats = extras["bonds_verifications_stats"] or det.get("bond_verifications_stats") or {}
            bonds_detail = {
                "open_positions_count": _si(m.get("open_positions_count")),
                "closed_positions_count": w_all["closed_trades"],
                "verifications_stats": v_stats,
                "scan_status": {
                    "status": feed.get("status"),
                    "markets_scanned": feed.get("markets_scanned"),
                    "prefilter_candidates": feed.get("prefilter_candidates"),
                    "book_passed_candidates": feed.get("book_passed_candidates"),
                    "verifications_approved": feed.get("verifications_approved"),
                    "window_closed_recheck": feed.get("window_closed_recheck"),
                    "dispute_stops": feed.get("dispute_stops"),
                    "vertex_verifications_today": feed.get("vertex_verifications_today"),
                    "scanned_at": feed.get("scanned_at"),
                },
                "skip_funnel": skips,
            }

        elif bid in ("poly_trackers",) or mtype == "poly_trackers":
            present_types.add("poly_trackers")
            skips = extras["trackers_skips"] or {
                str(s.get("action")): _si(s.get("count"))
                for s in (det.get("skip_summary") or [])
                if isinstance(s, dict)
            }
            feed = extras["trackers_feed"] or det.get("last_scan_summary") or {}
            live_evs = extras["trackers_live_events"] or [
                {
                    "event_slug": s.get("event_slug"),
                    "tracker_key": s.get("tracker_key"),
                    "current_count": s.get("current_count"),
                    "hours_remaining": s.get("hours_remaining"),
                    "proj_mean": s.get("proj_mean"),
                    "proj_std": s.get("proj_std"),
                    "best_edge_pct": _r2(_sf(s.get("best_edge")) * 100.0) if s.get("best_edge") is not None else None,
                    "best_bucket": s.get("best_bucket_label"),
                    "best_side": s.get("best_side"),
                }
                for s in (det.get("tracker_snapshots") or [])[:12]
                if isinstance(s, dict)
            ]
            trackers_detail = {
                "open_positions_count": _si(m.get("open_positions_count")),
                "closed_positions_count": w_all["closed_trades"],
                "live_trackers": live_evs,
                "scan_status": {
                    "active_trackings": feed.get("active_trackings"),
                    "events_evaluated": feed.get("events_evaluated"),
                    "events_stale": feed.get("events_stale"),
                    "events_window_edge": feed.get("events_window_edge"),
                    "entries_opened": feed.get("entries_opened"),
                    "recheck_closed": feed.get("recheck_closed"),
                    "take_profits": feed.get("take_profits"),
                    "ts": feed.get("ts"),
                },
                "skip_funnel": skips,
            }

        elif bid in ("poly_maker",) or mtype == "poly_maker":
            present_types.add("poly_maker")
            skips = extras["maker_skips"] or {
                str(s.get("action")): _si(s.get("count"))
                for s in (det.get("skip_summary") or [])
                if isinstance(s, dict)
            }
            msum = det.get("maker_summary") or {}
            maker_detail = {
                "summary": msum,
                "active_markets": extras["maker_markets"] or (det.get("maker_markets") or [])[:8],
                "daily_rewards": (det.get("maker_daily_rewards") or [])[:14],
                "last_tick": extras["maker_feed"] or det.get("last_tick_summary") or {},
                "skip_funnel": skips,
            }

    init_total = _sf(summary.get("initial_balance_usd"), sum(s["initial_deposit_usd"] for s in strategies_summary))
    realized_total = _sf(summary.get("realized_pnl_usd"), sum(s["realized_pnl_usd"] for s in strategies_summary))
    unreal_total = _sf(summary.get("unrealized_pnl_usd"), sum(s["unrealized_pnl_usd"] for s in strategies_summary))
    mtm_total = _r2(init_total + realized_total + unreal_total)
    total_pnl = _r2(realized_total + unreal_total)
    cash_total = _sf(summary.get("cash_usd"), sum(s["cash_usd"] for s in strategies_summary))
    open_cost_total = _sf(summary.get("open_cost_usd"), sum(s["open_cost_usd"] for s in strategies_summary))
    open_mtm_total = _sf(summary.get("open_mtm_value_usd"), open_cost_total + unreal_total)

    all_closed_sorted = sorted(all_closed, key=lambda x: str(x.get("closed_at") or ""), reverse=True)
    open_by_pnl = sorted(all_open, key=lambda x: x["unrealized_pnl_usd"])
    worst_open = open_by_pnl[:5]
    best_open = list(reversed(open_by_pnl[-5:]))
    seen_open_keys: set[tuple[str, str, str]] = set()
    top_10_open: list[dict[str, Any]] = []
    for item in best_open + worst_open:
        k = (item["bot_id"], item["market"], item["outcome"])
        if k not in seen_open_keys:
            seen_open_keys.add(k)
            top_10_open.append(item)

    geo = (snapshot.get("system") or {}).get("geoblock") or {}
    snap_env = str(snapshot.get("env") or "paper").strip().lower()
    live_exec_mode = str(snapshot.get("live_execution_mode") or "").strip().upper()
    if snap_env == "live":
        portfolio_mode = live_exec_mode or "LIVE_DRY_RUN"
    else:
        portfolio_mode = "PAPER_SIMULATION"

    facts_out: dict[str, Any] = {
        "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "env": snap_env,
        "live_execution_mode": live_exec_mode or None,
        "min_sample_size_rule": MIN_SAMPLE_SIZE,
        "portfolio": {
            "env": snap_env,
            "mode": portfolio_mode,
            "initial_deposit_usd": _r2(init_total),
            "current_mtm_equity_usd": mtm_total,
            "realized_balance_excl_open_usd": _r2(init_total + realized_total),
            "cash_usd": _r2(cash_total),
            "open_cost_usd": _r2(open_cost_total),
            "open_mtm_value_usd": _r2(open_mtm_total),
            "realized_pnl_usd": _r2(realized_total),
            "realized_pnl_pct": _r2((realized_total / init_total) * 100.0) if init_total > 0 else 0.0,
            "unrealized_pnl_usd": _r2(unreal_total),
            "total_pnl_usd": total_pnl,
            "total_pnl_pct": _r2((total_pnl / init_total) * 100.0) if init_total > 0 else 0.0,
            "open_positions_count": len(all_open),
            "closed_positions_count": len(all_closed),
            "active_strategies": sum(1 for s in strategies_summary if s["is_active"]),
            "total_strategies": len(strategies_summary),
        },
        "windows": {
            "24h": {**_window_stats(all_closed, now, 24.0), "buys": extras["buys_by_window"]["24h"]},
            "7d": {**_window_stats(all_closed, now, 168.0), "buys": extras["buys_by_window"]["7d"]},
            "all_time": {**_window_stats(all_closed, now, None), "buys": extras["buys_by_window"]["all"]},
        },
        "geoblock_preflight": {
            "blocked": geo.get("blocked"),
            "country": geo.get("country"),
            "via_proxy": geo.get("via_proxy"),
        },
        "strategies": strategies_summary,
    }
    if "poly_weather" in present_types:
        facts_out["weather_analytics"] = weather_detail
    if "poly_copy" in present_types:
        facts_out["copy_whales"] = {
            "top_5": copy_whales[:5],
            "bottom_5": list(reversed(copy_whales[-5:])) if len(copy_whales) > 5 else [],
            "all_ranked": copy_whales,
            "total_tracked": len(copy_whales),
        }
    if "poly_crypto" in present_types:
        facts_out["crypto_analytics"] = crypto_detail
    if "poly_sport" in present_types:
        facts_out["sport_analytics"] = sport_detail
    if "poly_arb" in present_types:
        facts_out["arb_analytics"] = arb_detail
    if "poly_bonds" in present_types:
        facts_out["bonds_analytics"] = bonds_detail
    if "poly_trackers" in present_types:
        facts_out["trackers_analytics"] = trackers_detail
    if "poly_maker" in present_types:
        facts_out["maker_analytics"] = maker_detail
    facts_out["recent_25_closed"] = all_closed_sorted[:25]
    facts_out["top_10_open_movers"] = top_10_open[:10]
    return facts_out


def build_facts_from_sqlite(
    portfolio: Any,
    db_paths: dict[str, str],
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Adapter for poly_tg_hub PortfolioSnapshot -> canonical facts dict (same schema as Web)."""
    bots_list: list[dict[str, Any]] = []
    for b in portfolio.bots:
        bid = b.target.id
        open_list = [
            {
                "market_label": p.market_label,
                "outcome": p.outcome,
                "cost_usd": p.cost_usd,
                "mtm_value_usd": p.mtm_value_usd,
                "unrealized_pnl_usd": p.unrealized_pnl_usd,
                "city": p.city,
                "source_wallet_label": p.source_wallet_label,
                "sport": p.sport,
                "asset": p.asset,
            }
            for p in b.open_positions
        ]
        closed_list = [
            {
                "market_label": p.market_label,
                "outcome": p.outcome,
                "entry_cost_usd": p.entry_cost_usd or p.cost_usd,
                "cost_usd": p.cost_usd,
                "payout_usd": p.payout_usd,
                "realized_pnl_usd": p.realized_pnl_usd,
                "close_status": p.close_status,
                "closed_at": p.closed_at,
                "city": p.city,
                "source_wallet_label": p.source_wallet_label,
                "sport": p.sport,
                "asset": p.asset,
            }
            for p in b.closed_positions
        ]
        details: dict[str, Any] = {}
        mtype = str(getattr(b.target, "module_type", "") or "")
        if bid in ("poly_copy", "live_poly_copy") or mtype == "poly_copy":
            details["wallets"] = b.top_whales
        elif bid in ("poly_sport", "live_poly_sport") or mtype == "poly_sport":
            details["last_scan_summary"] = b.sport_summary
        bots_list.append(
            {
                "id": bid,
                "module_type": mtype,
                "name": b.target.name,
                "db_path": db_paths.get(bid, b.target.db_path),
                "execution_mode": str(getattr(b, "execution_mode", "") or ""),
                "state": {"is_active": b.is_active, "pause_reason": b.pause_reason},
                "metrics": {
                    "initial_balance_usd": b.initial_balance_usd,
                    "cash_usd": b.cash_usd,
                    "open_cost_usd": b.open_cost_usd,
                    "open_mtm_value_usd": b.open_mtm_value_usd,
                    "realized_pnl_usd": b.realized_pnl_usd,
                    "unrealized_pnl_usd": b.unrealized_pnl_usd,
                    "mtm_equity_usd": b.mtm_equity_usd,
                    "open_positions_count": len(b.open_positions),
                },
                "open_positions": open_list,
                "closed_positions": closed_list,
                "details": details,
            }
        )

    inferred_env = "live" if any(str(b.get("id", "")).startswith("live_") for b in bots_list) else "paper"
    live_exec_mode = ""
    if inferred_env == "live":
        active_live = [b for b in bots_list if (b.get("state") or {}).get("is_active")]
        check_pool = active_live or bots_list
        if any(str(b.get("execution_mode") or "").upper() in ("MICRO_LIVE", "LIVE") for b in check_pool):
            live_exec_mode = "MICRO_LIVE"
        else:
            live_exec_mode = "LIVE_DRY_RUN"
    pseudo_snapshot = {
        "env": inferred_env,
        "live_execution_mode": live_exec_mode,
        "summary": {
            "initial_balance_usd": portfolio.initial_deposit_usd,
            "cash_usd": portfolio.cash_usd,
            "open_cost_usd": portfolio.open_cost_usd,
            "open_mtm_value_usd": portfolio.open_cost_usd + portfolio.unrealized_pnl_usd,
            "realized_pnl_usd": portfolio.realized_pnl_usd,
            "unrealized_pnl_usd": portfolio.unrealized_pnl_usd,
        },
        "bots": bots_list,
        "system": {},
    }
    filtered_db_paths = {b["id"]: b["db_path"] for b in bots_list if b.get("db_path")}
    return build_facts_from_snapshot(pseudo_snapshot, db_paths=filtered_db_paths, now_utc=now_utc)


def render_facts_json(facts: dict[str, Any]) -> str:
    return json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
