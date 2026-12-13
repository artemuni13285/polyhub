#!/usr/bin/env python3
"""Multi-category Polymarket Copy-Trading Whale Audit (Data API v2).

Harvests profitable wallets across all major Polymarket Data API v2 leaderboards
(sports, esports, crypto, politics, culture, economics, finance, tech, overall),
evaluates BOTH closed positions AND unredeemed losses (REDEEMABLE_LOST) sorted
chronologically (sort_by=TIMESTAMP) to eliminate survivorship bias, filters out
scalpers, market makers, bond farmers, weather bots, and one-hit wonders, and
produces a ranked ~40-wallet shortlist (.csv + .md) plus a balanced Top-12.

Read-only public API script — never modifies any running bot or SQLite database.
"""

from __future__ import annotations

import asyncio
import csv
import json
import math
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DATA_API_BASE = "https://data-api.polymarket.com/v2"

CURRENT_TRACKED: dict[str, str] = {
    "0x629c2844d5c0e36774a67fe10dcd43ca31a76c01": "CoffeeDespiser",
    "0x934a375567da25fb5b8989b870d62087fd4ca684": "Richidd",
    "0x77958accec3edfc6ea0194e8fb954647456b9a17": "0x7795...9a17",
    "0xe2b1fc269d0c2e27da11fadd1d9596fe28227d2a": "New.Jeans",
    "0x054964a95e2cb3fc2105a62a1edf3da44979c052": "COMEONDUDE",
}

# Strict rejection regexes
SHORT_CRYPTO_SCALP_RE = re.compile(
    r"(updown-(?:5m|15m|30m|1h|4h)|up-or-down|(?:5|15)-?min|bitcoin up or down|"
    r"ethereum up or down|solana up or down|xrp up or down|dogecoin up or down|"
    r"\b5m\b|\b15m\b|15-minute|5-minute|hourly-up-or-down)",
    re.IGNORECASE,
)

WEATHER_RE = re.compile(
    r"(highest temperature|lowest temperature|temperature in |°f\b|°c\b|"
    r"precipitation|rainfall|snowfall|weather|hurricane|tropical storm)",
    re.IGNORECASE,
)

# Category classification regexes
ESPORTS_RE = re.compile(
    r"(counter-strike|\bcs2\b|\bcsgo\b|dota\s*2|league of legends|\blol:|valorant|"
    r"call of duty|overwatch|rocket league|rainbow six|pubg|pgl major|esl pro|"
    r"blast premier|iem |dreamleague|map \d+ winner|\(bo[35]\)|esports|hltv|"
    r"lol-|cs2-|dota2-|val-)",
    re.IGNORECASE,
)

SPORTS_RE = re.compile(
    r"(\bnba\b|\bnhl\b|\bnfl\b|\bmlb\b|\bufc\b|\bmma\b|\bncaa\b|\batp\b|\bwta\b|"
    r"\buefa\b|\bfifa\b|\bepl\b|premier league|champions league|europa league|"
    r"la liga|serie a|bundesliga|ligue 1|mls\b|formula 1|\bf1\b|grand prix|"
    r"tennis|boxing|cricket|golf|pga|stanley cup|super bowl|world series|"
    r"o/u \d|spread:|moneyline|both teams to score|win on 202\d|fc vs\.|vs\. .*(fc|united|city)|"
    r"nba-|nhl-|nfl-|mlb-|ucl-|epl-|ufc-|atp-|wta-|cbb-|cfb-|soccer-|"
    r"celtics|lakers|knicks|heat|spurs|bucks|grizzlies|rockets|bulls|clippers|"
    r"warriors|nuggets|suns|mavericks|sixers|nets|raptors|hawks|pacers|magic|"
    r"pistons|cavaliers|hornets|wizards|timberwolves|thunder|blazers|jazz|kings|pelicans)",
    re.IGNORECASE,
)

CRYPTO_MACRO_RE = re.compile(
    r"(bitcoin|\bbtc\b|ethereum|\beth\b|solana|\bsol\b|\bxrp\b|dogecoin|\bdoge\b|"
    r"hyperliquid|monad|megaeth|airdrop|\bfdv\b|market cap|token launch|"
    r"\bfed\b|fomc|interest rate|rate cut|basis points|\bcpi\b|inflation|\bgdp\b|"
    r"unemployment|nonfarm|payroll|recession|s&p 500|nasdaq|gold price|crude oil|"
    r"treasury|tariff|stock|nvda|tsla|aapl|msft|meta|amzn|googl|silver|microstrategy|etf)",
    re.IGNORECASE,
)

EVENTS_MENTIONS_RE = re.compile(
    r"(tweet|tweets|elon musk|truth social|say \"|mentions|mention |press conference|"
    r"speech|interview|rogan|mrbeast|youtube|spotify|box office|grossing|oscar|"
    r"grammy|emmy|billboard|netflix|album|movie|gta|openai|anthropic|gemini|gpt-|"
    r"claude|deepseek|tiktok|trump|biden|senate|house|election|mayor|governor|"
    r"prime minister|president|parliament|cabinet|nominee|supreme court|shutdown|"
    r"ceasefire|nobel|time person|pope|approval rating)",
    re.IGNORECASE,
)


@dataclass
class SeedWallet:
    address: str
    user_name: str
    lb_month_pnl: float
    lb_month_vol: float
    lb_week_pnl: float
    lb_categories: set[str]


@dataclass
class AuditedWallet:
    address: str
    display_name: str
    short_addr: str
    profile_url: str
    category: str
    category_breakdown: str
    trades_30d: int
    raw_fills_30d: int
    last_trade_date: str
    days_since_last_trade: float
    orders_per_day: float
    closed_markets: int
    wins: int
    losses: int
    win_rate_pct: float
    realized_pnl_usd: float
    turnover_usd: float
    roi_pct: float
    lb_month_pnl: float
    avg_entry_price: float
    avg_trade_usd: float
    copyable_buys_30d: int
    median_horizon_hours: float
    two_sided_pct: float
    short_crypto_pct: float
    weather_pct: float
    top1_pnl_share_pct: float
    score: float
    verdict: str
    is_currently_tracked: bool
    reject_reason: str = ""


def _short_addr(addr: str) -> str:
    return f"{addr[:6]}...{addr[-4:]}"


def _display_name(name: str, addr: str) -> str:
    clean = (name or "").strip()
    if not clean or clean.lower().startswith(addr.lower()[:12]):
        return _short_addr(addr)
    if len(clean) > 22:
        return clean[:20] + "…"
    return clean


def _parse_end_date_ts(raw: str | None) -> int | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            dt = datetime.fromisoformat(f"{s}T23:59:59+00:00")
        else:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _classify_market(title: str, slug: str, event_slug: str = "") -> str:
    blob = f"{title} {slug} {event_slug}".strip()
    if WEATHER_RE.search(blob):
        return "Погода"
    if ESPORTS_RE.search(blob):
        return "Киберспорт"
    if SPORTS_RE.search(blob):
        return "Спорт"
    if CRYPTO_MACRO_RE.search(blob):
        return "Крипта-короткая"
    if EVENTS_MENTIONS_RE.search(blob):
        return "События/Упоминания"
    return "События/Упоминания"


def _aggregate_orders(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, int], dict[str, Any]] = {}
    for t in trades:
        tid = str(t.get("token_id") or "")
        side = str(t.get("side") or "").upper()
        ts = int(t.get("timestamp") or 0)
        bucket = ts // 5
        key = (tid, side, bucket)
        size = float(t.get("size") or 0.0)
        price = float(t.get("price") or 0.0)
        usdc = float(t.get("usdc_size") or 0.0)
        if usdc <= 0.0 and size > 0.0 and price > 0.0:
            usdc = size * price

        if key not in grouped:
            grouped[key] = {
                "token_id": tid,
                "condition_id": str(t.get("condition_id") or ""),
                "side": side,
                "timestamp": ts,
                "usdc_size": usdc,
                "shares": size,
                "pw_sum": price * (usdc if usdc > 0 else 1.0),
                "pw": usdc if usdc > 0 else 1.0,
                "title": str(t.get("title") or ""),
                "slug": str(t.get("slug") or ""),
                "event_slug": str(t.get("event_slug") or ""),
            }
        else:
            rec = grouped[key]
            rec["usdc_size"] += usdc
            rec["shares"] += size
            rec["pw_sum"] += price * (usdc if usdc > 0 else 1.0)
            rec["pw"] += usdc if usdc > 0 else 1.0
            rec["timestamp"] = max(rec["timestamp"], ts)

    out: list[dict[str, Any]] = []
    for rec in grouped.values():
        rec["price"] = rec["pw_sum"] / rec["pw"] if rec["pw"] > 0 else 0.0
        out.append(rec)
    return out


class AsyncDataClient:
    def __init__(self, concurrency: int = 12) -> None:
        self._sem = asyncio.Semaphore(concurrency)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> AsyncDataClient:
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(18.0, connect=10.0),
            headers={"User-Agent": "Mozilla/5.0 (compatible; PolyHubWhaleAudit/1.0)"},
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
        )
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any] | None:
        assert self._client is not None
        url = f"{DATA_API_BASE}{path}"
        for attempt in range(4):
            try:
                async with self._sem:
                    resp = await self._client.get(url, params=params)
                if resp.status_code == 429:
                    await asyncio.sleep(min(1.5 * (attempt + 1), 6.0))
                    continue
                if resp.status_code >= 500:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                if resp.status_code != 200:
                    return None
                data = resp.json()
                return data if isinstance(data, dict) else None
            except Exception:
                await asyncio.sleep(0.8 * (attempt + 1))
        return None

    async def fetch_leaderboard(
        self, time_period: str, category: str, pages: int = 2
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(pages):
            params: dict[str, Any]
            if cursor:
                params = {"cursor": cursor}
            else:
                params = {
                    "time_period": time_period,
                    "category": category,
                    "order_by": "pnl",
                    "limit": 50,
                }
            payload = await self.get_json("/leaderboard", params)
            if not payload:
                break
            items = payload.get("data") or []
            if not isinstance(items, list) or not items:
                break
            results.extend(items)
            pag = payload.get("pagination") or {}
            cursor = pag.get("next_cursor") if pag.get("has_more") else None
            if not cursor:
                break
        return results

    async def fetch_trades_30d(self, user: str, start_ts: int, max_pages: int = 2) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params: dict[str, Any]
            if cursor:
                params = {"cursor": cursor}
            else:
                params = {"user": user, "type": "TRADE", "limit": 500, "start": start_ts}
            payload = await self.get_json("/activity", params)
            if not payload:
                break
            items = payload.get("data") or []
            if not isinstance(items, list) or not items:
                break
            results.extend(items)
            pag = payload.get("pagination") or {}
            cursor = pag.get("next_cursor") if pag.get("has_more") else None
            if not cursor:
                break
        return results

    async def fetch_positions(
        self, user: str, status: str, max_pages: int = 2, limit: int = 250
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params: dict[str, Any]
            if cursor:
                params = {"cursor": cursor}
            else:
                params = {
                    "user": user,
                    "status": status,
                    "sort_by": "TIMESTAMP",
                    "limit": limit,
                }
            payload = await self.get_json("/positions", params)
            if not payload:
                break
            items = payload.get("data") or []
            if not isinstance(items, list) or not items:
                break
            results.extend(items)
            pag = payload.get("pagination") or {}
            cursor = pag.get("next_cursor") if pag.get("has_more") else None
            if not cursor:
                break
        return results


async def harvest_seed_wallets(client: AsyncDataClient) -> list[SeedWallet]:
    queries: list[tuple[str, str, int]] = [
        ("month", "sports", 4),
        ("week", "sports", 3),
        ("month", "esports", 4),
        ("week", "esports", 2),
        ("month", "crypto", 4),
        ("week", "crypto", 2),
        ("month", "politics", 3),
        ("week", "politics", 2),
        ("month", "culture", 3),
        ("week", "culture", 2),
        ("month", "economics", 3),
        ("month", "finance", 3),
        ("month", "tech", 3),
        ("month", "overall", 3),
        ("week", "overall", 2),
    ]

    print(f"[1/3] Harvesting seeds from {len(queries)} leaderboard slices...", flush=True)
    tasks = [client.fetch_leaderboard(tp, cat, pages) for tp, cat, pages in queries]
    all_pages = await asyncio.gather(*tasks)

    seeds: dict[str, SeedWallet] = {}
    for (tp, cat, _), items in zip(queries, all_pages):
        for row in items:
            addr = str(row.get("user_id") or "").strip().lower()
            if not addr.startswith("0x") or len(addr) != 42:
                continue
            pnl = float(row.get("pnl") or 0.0)
            vol = float(row.get("volume") or 0.0)
            if pnl < 500.0:
                continue
            uname = str(row.get("user_name") or "").strip()
            if addr not in seeds:
                seeds[addr] = SeedWallet(
                    address=addr,
                    user_name=uname,
                    lb_month_pnl=pnl if tp == "month" else 0.0,
                    lb_month_vol=vol if tp == "month" else 0.0,
                    lb_week_pnl=pnl if tp == "week" else 0.0,
                    lb_categories={cat},
                )
            else:
                s = seeds[addr]
                s.lb_categories.add(cat)
                if tp == "month" and (cat == "overall" or pnl > s.lb_month_pnl):
                    s.lb_month_pnl = max(s.lb_month_pnl, pnl)
                    s.lb_month_vol = max(s.lb_month_vol, vol)
                if tp == "week":
                    s.lb_week_pnl = max(s.lb_week_pnl, pnl)
                if uname and (not s.user_name or s.user_name.lower().startswith("0x")):
                    s.user_name = uname

    # Always include our 5 currently tracked wallets for transparent comparison
    for addr, label in CURRENT_TRACKED.items():
        if addr not in seeds:
            seeds[addr] = SeedWallet(
                address=addr,
                user_name=label,
                lb_month_pnl=0.0,
                lb_month_vol=0.0,
                lb_week_pnl=0.0,
                lb_categories={"current"},
            )
        else:
            if not seeds[addr].user_name or seeds[addr].user_name.lower().startswith("0x"):
                seeds[addr].user_name = label

    # Build balanced evaluation pool (up to 420 wallets, guaranteeing every category is well-sampled)
    by_cat: dict[str, list[SeedWallet]] = defaultdict(list)
    for s in seeds.values():
        for c in s.lb_categories:
            by_cat[c].append(s)

    selected: dict[str, SeedWallet] = {}
    for addr in CURRENT_TRACKED:
        selected[addr] = seeds[addr]

    for cat in ["sports", "esports", "crypto", "culture", "politics", "economics", "finance", "tech", "overall"]:
        bucket = sorted(
            by_cat.get(cat, []),
            key=lambda x: max(x.lb_month_pnl, x.lb_week_pnl * 3.0),
            reverse=True,
        )
        for s in bucket[:100]:
            selected[s.address] = s

    pool = list(selected.values())
    print(f"      Unique seeds harvested: {len(seeds)}, evaluating pool: {len(pool)}", flush=True)
    return pool


def _format_horizon(hours: float) -> str:
    if hours < 24.0:
        return f"{hours:.1f}ч"
    return f"{hours / 24.0:.1f}д"


def _build_verdict(w: AuditedWallet) -> str:
    strengths: list[str] = []
    risks: list[str] = []

    if w.roi_pct >= 25.0:
        strengths.append(f"высокий ROI {w.roi_pct:+.1f}%")
    elif w.roi_pct >= 12.0:
        strengths.append(f"стабильный ROI {w.roi_pct:+.1f}%")
    else:
        strengths.append(f"умеренный ROI {w.roi_pct:+.1f}%")

    if w.win_rate_pct >= 68.0:
        strengths.append(f"WR {w.win_rate_pct:.0f}% на {w.closed_markets} рынках")
    elif w.closed_markets >= 80:
        strengths.append(f"крупная выборка ({w.closed_markets} рынков)")

    if w.median_horizon_hours <= 48.0:
        strengths.append(f"быстрый расчёт ({_format_horizon(w.median_horizon_hours)})")
    elif w.median_horizon_hours <= 7 * 24.0:
        strengths.append(f"короткий горизонт ({_format_horizon(w.median_horizon_hours)})")

    if w.avg_trade_usd >= 5000.0:
        risks.append(f"крупный чек ~${w.avg_trade_usd:,.0f} (риск проскальзывания)")
    elif w.avg_entry_price >= 0.78:
        risks.append(f"дорогой вход ${w.avg_entry_price:.2f} (узкий запас на комиссию)")
    elif w.avg_entry_price <= 0.25:
        risks.append(f"высокая дисперсия (вход ${w.avg_entry_price:.2f})")

    if w.orders_per_day >= 25.0:
        risks.append(f"частые сделки ({w.orders_per_day:.1f}/д)")
    elif w.orders_per_day < 0.5:
        risks.append("редкие сигналы")

    if w.two_sided_pct >= 8.0:
        risks.append(f"редкий хедж ({w.two_sided_pct:.0f}% двусторон.)")
    if w.top1_pnl_share_pct >= 35.0:
        risks.append(f"топ-1 сделка = {w.top1_pnl_share_pct:.0f}% профита")

    s_txt = ", ".join(strengths[:2])
    r_txt = risks[0] if risks else "чистый направленный профиль"
    return f"{s_txt}; {r_txt}"


async def evaluate_seed(
    client: AsyncDataClient,
    seed: SeedWallet,
    now_ts: int,
) -> AuditedWallet:
    start_30d = now_ts - 30 * 86400
    is_current = seed.address in CURRENT_TRACKED

    trades_30d, closed_pos, lost_pos, open_pos = await asyncio.gather(
        client.fetch_trades_30d(seed.address, start_30d, max_pages=2),
        client.fetch_positions(seed.address, "CLOSED", max_pages=1, limit=250),
        client.fetch_positions(seed.address, "REDEEMABLE_LOST", max_pages=1, limit=250),
        client.fetch_positions(seed.address, "OPEN", max_pages=1, limit=200),
    )

    # Extract display name from any payload if available
    uname = seed.user_name
    for src_list in (trades_30d, closed_pos, lost_pos):
        if src_list and isinstance(src_list[0], dict):
            n = str(src_list[0].get("name") or "").strip()
            if n and not n.lower().startswith("0x"):
                uname = n
                break
    if is_current:
        uname = CURRENT_TRACKED[seed.address]

    disp = _display_name(uname, seed.address)
    short = _short_addr(seed.address)
    profile_url = f"https://polymarket.com/profile/{seed.address}"

    # 1. Analyze 30d trades
    orders = _aggregate_orders(trades_30d)
    raw_fills = len(trades_30d)
    timestamps = [int(t.get("timestamp") or 0) for t in trades_30d if int(t.get("timestamp") or 0) > 0]
    if timestamps:
        newest_ts = max(timestamps)
        oldest_ts = min(timestamps)
        days_inactive = max(0.0, (now_ts - newest_ts) / 86400.0)
        last_trade_date = datetime.fromtimestamp(newest_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        # Span: if we hit the 1000-fill cap in < 30 days, compute real daily rate over covered span!
        span_days = max(1.0, (now_ts - oldest_ts) / 86400.0) if raw_fills >= 950 else 30.0
    else:
        newest_ts = 0
        days_inactive = 999.0
        last_trade_date = "—"
        span_days = 30.0

    orders_per_day = len(orders) / span_days
    raw_fills_per_day = raw_fills / span_days

    buy_orders = [o for o in orders if o["side"] == "BUY"]
    # Two-sided buying check per condition_id
    bought_tokens_by_cond: dict[str, set[str]] = defaultdict(set)
    for o in buy_orders:
        if o["condition_id"] and o["token_id"]:
            bought_tokens_by_cond[o["condition_id"]].add(o["token_id"])
    cond_cnt = len(bought_tokens_by_cond)
    two_sided_conds = sum(1 for toks in bought_tokens_by_cond.values() if len(toks) >= 2)
    two_sided_pct = (two_sided_conds / cond_cnt * 100.0) if cond_cnt > 0 else 0.0

    # Short-crypto scalper & weather checks on 30d buy orders
    scalp_hits = sum(
        1
        for o in buy_orders
        if SHORT_CRYPTO_SCALP_RE.search(f"{o['title']} {o['slug']} {o['event_slug']}")
    )
    weather_hits = sum(
        1
        for o in buy_orders
        if WEATHER_RE.search(f"{o['title']} {o['slug']} {o['event_slug']}")
    )
    short_crypto_pct = (scalp_hits / len(buy_orders) * 100.0) if buy_orders else 0.0
    weather_pct_30d = (weather_hits / len(buy_orders) * 100.0) if buy_orders else 0.0

    avg_trade_usd = (
        statistics.mean([o["usdc_size"] for o in buy_orders if o["usdc_size"] > 0])
        if any(o["usdc_size"] > 0 for o in buy_orders)
        else 0.0
    )
    copyable_buys_30d = sum(
        1
        for o in buy_orders
        if o["usdc_size"] >= 200.0 and 0.10 <= o["price"] <= 0.88
    )

    # 2. Combine CLOSED + REDEEMABLE_LOST + dead/worthless OPEN (<= 2c) positions!
    # Including dead OPEN positions eliminates wallets hiding huge unredeemed losses in OPEN.
    cutoff_90d = now_ts - 90 * 86400
    dead_open = [
        p
        for p in open_pos
        if float(p.get("current_price") or 1.0) <= 0.02
        and float(p.get("total_cost_usdc") or p.get("entry_cost_usdc") or 0.0) >= 1.0
    ]
    settled_map: dict[tuple[str, str], dict[str, Any]] = {}
    for p in closed_pos + lost_pos + dead_open:
        cid = str(p.get("condition_id") or "")
        tid = str(p.get("token_id") or "")
        if not cid or not tid:
            continue
        key = (cid, tid)
        if key in settled_map:
            continue
        last_ev = int(p.get("last_event_at") or 0)
        if last_ev > 0 and last_ev < cutoff_90d:
            continue
        settled_map[key] = p

    # Aggregate settled positions by condition_id (1 market = 1 independent outcome!)
    by_market: dict[str, dict[str, Any]] = {}
    horizons_hours: list[float] = []
    entry_prices: list[float] = []
    cat_counter: Counter[str] = Counter()
    settled_scalp = 0
    settled_weather = 0

    for p in settled_map.values():
        cid = str(p.get("condition_id") or "")
        avg_px = float(p.get("avg_price") or 0.0)
        tot_sz = float(p.get("total_size") or 0.0)
        fees = float(p.get("entry_fees_usdc") or 0.0)
        tot_cost_field = float(p.get("total_cost_usdc") or 0.0)
        cost_basis = max(tot_sz * avg_px + fees, tot_cost_field)
        if cost_basis < 1.0:
            continue

        pnl = float(p.get("total_pnl") or 0.0)
        if abs(pnl) < 1e-9 and p.get("realized_pnl") is not None:
            pnl = float(p.get("realized_pnl") or 0.0) + float(p.get("unrealized_pnl") or 0.0)

        title = str(p.get("title") or "")
        slug = str(p.get("slug") or "")
        event_slug = str(p.get("event_slug") or "")
        blob = f"{title} {slug} {event_slug}"

        if SHORT_CRYPTO_SCALP_RE.search(blob):
            settled_scalp += 1
        if WEATHER_RE.search(blob):
            settled_weather += 1

        cat_counter[_classify_market(title, slug, event_slug)] += 1

        if 0.01 < avg_px < 0.999:
            entry_prices.append(avg_px)

        first_at = int(p.get("first_entry_at") or 0)
        last_at = int(p.get("last_event_at") or 0)
        end_ts = _parse_end_date_ts(p.get("end_date"))
        if first_at > 0:
            target_ts = end_ts if (end_ts and end_ts >= first_at) else last_at
            if target_ts > first_at:
                hrs = (target_ts - first_at) / 3600.0
                if 0.0 <= hrs <= 365 * 24:
                    horizons_hours.append(hrs)

        if cid not in by_market:
            by_market[cid] = {"cost": cost_basis, "pnl": pnl, "tokens": 1}
        else:
            by_market[cid]["cost"] += cost_basis
            by_market[cid]["pnl"] += pnl
            by_market[cid]["tokens"] += 1

    # Also blend 30d buy orders into category classification & entry prices
    for o in buy_orders:
        cat_counter[_classify_market(o["title"], o["slug"], o["event_slug"])] += 1
        if 0.01 < o["price"] < 0.999:
            entry_prices.append(o["price"])

    closed_markets = len(by_market)
    wins = sum(1 for m in by_market.values() if m["pnl"] > 0.01)
    losses = sum(1 for m in by_market.values() if m["pnl"] < -0.01)
    decided = wins + losses
    win_rate_pct = (wins / decided * 100.0) if decided > 0 else 0.0

    realized_pnl = sum(m["pnl"] for m in by_market.values())
    turnover_usd = sum(m["cost"] for m in by_market.values())
    roi_pct = (realized_pnl / turnover_usd * 100.0) if turnover_usd > 0 else 0.0

    max_single_win = max((m["pnl"] for m in by_market.values() if m["pnl"] > 0), default=0.0)
    top1_share_net = (max_single_win / realized_pnl * 100.0) if realized_pnl > 0 else 100.0

    avg_entry_price = statistics.mean(entry_prices) if entry_prices else 0.0
    median_horizon_hours = statistics.median(horizons_hours) if horizons_hours else 999.0

    settled_total = len(settled_map)
    settled_scalp_pct = (settled_scalp / settled_total * 100.0) if settled_total else 0.0
    settled_weather_pct = (settled_weather / settled_total * 100.0) if settled_total else 0.0
    short_crypto_pct_final = max(short_crypto_pct, settled_scalp_pct)
    weather_pct_final = max(weather_pct_30d, settled_weather_pct)

    # Also check two-sided rate on settled markets
    settled_two_sided = sum(1 for m in by_market.values() if m["tokens"] >= 2)
    settled_two_sided_pct = (settled_two_sided / closed_markets * 100.0) if closed_markets else 0.0
    two_sided_final = max(two_sided_pct, settled_two_sided_pct)

    # Determine primary category
    non_weather_cats = {k: v for k, v in cat_counter.items() if k != "Погода"}
    total_cat_votes = sum(non_weather_cats.values())
    if total_cat_votes > 0:
        top_cat, top_cnt = max(non_weather_cats.items(), key=lambda kv: kv[1])
        primary_cat = top_cat if (top_cnt / total_cat_votes) >= 0.52 else "Микс"
        breakdown = ", ".join(
            f"{k}:{int(round(v / total_cat_votes * 100))}%"
            for k, v in sorted(non_weather_cats.items(), key=lambda kv: kv[1], reverse=True)[:3]
        )
    else:
        primary_cat = "Микс"
        breakdown = "—"

    # Apply strict copyability filters
    reject = ""
    if days_inactive > 14.0:
        reject = f"inactive_{days_inactive:.0f}d"
    elif len(buy_orders) < 5:
        reject = f"too_few_recent_buys_{len(buy_orders)}"
    elif copyable_buys_30d < 5:
        reject = f"tiny_bets_only_{copyable_buys_30d}_ge200"
    elif orders_per_day > 60.0 or raw_fills_per_day > 110.0:
        reject = f"hft_bot_{orders_per_day:.1f}ord/d"
    elif two_sided_final > 18.0:
        reject = f"two_sided_mm_{two_sided_final:.0f}%"
    elif short_crypto_pct_final > 15.0:
        reject = f"short_crypto_scalper_{short_crypto_pct_final:.0f}%"
    elif weather_pct_final > 25.0:
        reject = f"weather_trader_{weather_pct_final:.0f}%"
    elif closed_markets < 20:
        reject = f"low_sample_{closed_markets}mkts"
    elif realized_pnl <= 200.0:
        reject = f"non_positive_settled_pnl_{realized_pnl:.0f}"
    elif roi_pct < 3.0:
        reject = f"low_roi_{roi_pct:.1f}%"
    elif avg_entry_price > 0.85 or avg_entry_price < 0.14:
        reject = f"bad_entry_px_{avg_entry_price:.2f}"
    elif median_horizon_hours > 30.0 * 24.0:
        reject = f"long_horizon_{median_horizon_hours/24.0:.1f}d"
    elif top1_share_net > 50.0:
        reject = f"one_hit_wonder_{top1_share_net:.0f}%"

    # Composite copyability score (higher is better)
    if not reject:
        roi_term = min(roi_pct, 80.0) * 1.15
        wr_term = max(0.0, win_rate_pct - 45.0) * 0.90
        sample_term = min(math.log1p(closed_markets) * 7.5, 42.0)
        horizon_days = median_horizon_hours / 24.0
        horizon_bonus = 18.0 if horizon_days <= 3.0 else (12.0 if horizon_days <= 7.0 else (6.0 if horizon_days <= 14.0 else 0.0))
        recency_bonus = 10.0 if days_inactive <= 2.0 else (6.0 if days_inactive <= 5.0 else 2.0)
        entry_sweet = 10.0 if (0.30 <= avg_entry_price <= 0.72) else (4.0 if (0.20 <= avg_entry_price <= 0.80) else 0.0)
        freq_bonus = 8.0 if (1.0 <= orders_per_day <= 15.0) else (3.0 if orders_per_day <= 30.0 else -5.0)
        size_penalty = -10.0 if avg_trade_usd > 15000.0 else (-4.0 if avg_trade_usd > 5000.0 else 0.0)
        conc_penalty = -max(0.0, top1_share_net - 25.0) * 0.45
        mm_penalty = -two_sided_final * 0.5
        score = round(
            roi_term + wr_term + sample_term + horizon_bonus + recency_bonus + entry_sweet + freq_bonus + size_penalty + conc_penalty + mm_penalty,
            2,
        )
    else:
        score = -1.0

    rec = AuditedWallet(
        address=seed.address,
        display_name=disp,
        short_addr=short,
        profile_url=profile_url,
        category=primary_cat,
        category_breakdown=breakdown,
        trades_30d=len(orders),
        raw_fills_30d=raw_fills,
        last_trade_date=last_trade_date,
        days_since_last_trade=round(days_inactive, 1),
        orders_per_day=round(orders_per_day, 2),
        closed_markets=closed_markets,
        wins=wins,
        losses=losses,
        win_rate_pct=round(win_rate_pct, 1),
        realized_pnl_usd=round(realized_pnl, 2),
        turnover_usd=round(turnover_usd, 2),
        roi_pct=round(roi_pct, 1),
        lb_month_pnl=round(seed.lb_month_pnl, 2),
        avg_entry_price=round(avg_entry_price, 2),
        avg_trade_usd=round(avg_trade_usd, 0),
        copyable_buys_30d=copyable_buys_30d,
        median_horizon_hours=round(median_horizon_hours, 1),
        two_sided_pct=round(two_sided_final, 1),
        short_crypto_pct=round(short_crypto_pct_final, 1),
        weather_pct=round(weather_pct_final, 1),
        top1_pnl_share_pct=round(top1_share_net, 1),
        score=score,
        verdict="",
        is_currently_tracked=is_current,
        reject_reason=reject,
    )
    rec.verdict = _build_verdict(rec) if not reject else f"отклонён: {reject}"
    return rec


def select_balanced_shortlist(passed: list[AuditedWallet], target: int = 40) -> list[AuditedWallet]:
    by_cat: dict[str, list[AuditedWallet]] = defaultdict(list)
    for w in sorted(passed, key=lambda x: x.score, reverse=True):
        by_cat[w.category].append(w)

    # Guarantee strong diversity across all 5 buckets before filling remaining slots by score
    quotas = {
        "Спорт": 12,
        "Киберспорт": 9,
        "Крипта-короткая": 7,
        "События/Упоминания": 7,
        "Микс": 5,
    }
    picked: list[AuditedWallet] = []
    seen: set[str] = set()

    for cat, q in quotas.items():
        for w in by_cat.get(cat, [])[:q]:
            if w.address not in seen:
                picked.append(w)
                seen.add(w.address)

    if len(picked) < target:
        for w in sorted(passed, key=lambda x: x.score, reverse=True):
            if w.address not in seen:
                picked.append(w)
                seen.add(w.address)
            if len(picked) >= target:
                break

    picked.sort(key=lambda x: x.score, reverse=True)
    return picked[:target]


def select_balanced_top12(shortlist: list[AuditedWallet]) -> list[AuditedWallet]:
    quotas = {
        "Спорт": 4,
        "Киберспорт": 3,
        "Крипта-короткая": 2,
        "События/Упоминания": 2,
        "Микс": 1,
    }
    by_cat: dict[str, list[AuditedWallet]] = defaultdict(list)
    for w in shortlist:
        by_cat[w.category].append(w)

    top12: list[AuditedWallet] = []
    seen: set[str] = set()
    for cat, q in quotas.items():
        # Prefer wallets with active daily cadence >= 0.4/d and entry price 0.25..0.78
        bucket = sorted(
            by_cat.get(cat, []),
            key=lambda x: (
                1 if (x.days_since_last_trade <= 4.0 and 0.28 <= x.avg_entry_price <= 0.78) else 0,
                x.score,
            ),
            reverse=True,
        )
        for w in bucket[:q]:
            if w.address not in seen:
                top12.append(w)
                seen.add(w.address)

    for w in shortlist:
        if len(top12) >= 12:
            break
        if w.address not in seen:
            top12.append(w)
            seen.add(w.address)

    top12.sort(key=lambda x: x.score, reverse=True)
    return top12[:12]


def write_outputs(
    shortlist: list[AuditedWallet],
    top12: list[AuditedWallet],
    current_audited: list[AuditedWallet],
    stats_summary: dict[str, Any],
    out_dir: Path,
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "whale_audit_20261213.csv"
    md_path = out_dir / "whale_audit_20261213.md"

    # 1. Write CSV
    fields = [
        "rank",
        "display_name",
        "short_addr",
        "address",
        "profile_url",
        "category",
        "category_breakdown",
        "trades_30d",
        "last_trade_date",
        "orders_per_day",
        "closed_markets",
        "wins",
        "losses",
        "win_rate_pct",
        "realized_pnl_usd",
        "turnover_usd",
        "roi_pct",
        "lb_month_pnl",
        "avg_entry_price",
        "avg_trade_usd",
        "copyable_buys_30d",
        "median_horizon_hours",
        "median_horizon_str",
        "two_sided_pct",
        "short_crypto_pct",
        "weather_pct",
        "top1_pnl_share_pct",
        "score",
        "is_currently_tracked",
        "verdict",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for idx, w in enumerate(shortlist, start=1):
            writer.writerow(
                {
                    "rank": idx,
                    "display_name": w.display_name,
                    "short_addr": w.short_addr,
                    "address": w.address,
                    "profile_url": w.profile_url,
                    "category": w.category,
                    "category_breakdown": w.category_breakdown,
                    "trades_30d": w.trades_30d,
                    "last_trade_date": w.last_trade_date,
                    "orders_per_day": w.orders_per_day,
                    "closed_markets": w.closed_markets,
                    "wins": w.wins,
                    "losses": w.losses,
                    "win_rate_pct": w.win_rate_pct,
                    "realized_pnl_usd": w.realized_pnl_usd,
                    "turnover_usd": w.turnover_usd,
                    "roi_pct": w.roi_pct,
                    "lb_month_pnl": w.lb_month_pnl,
                    "avg_entry_price": w.avg_entry_price,
                    "avg_trade_usd": w.avg_trade_usd,
                    "copyable_buys_30d": w.copyable_buys_30d,
                    "median_horizon_hours": w.median_horizon_hours,
                    "median_horizon_str": _format_horizon(w.median_horizon_hours),
                    "two_sided_pct": w.two_sided_pct,
                    "short_crypto_pct": w.short_crypto_pct,
                    "weather_pct": w.weather_pct,
                    "top1_pnl_share_pct": w.top1_pnl_share_pct,
                    "score": w.score,
                    "is_currently_tracked": w.is_currently_tracked,
                    "verdict": w.verdict,
                }
            )

    # 2. Write Markdown Report
    cat_counts = Counter(w.category for w in shortlist)
    lines: list[str] = [
        "# Аудит копируемых кошельков Polymarket (2026-12-13)",
        "",
        f"> Сгенерировано: `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}` | Источник: Polymarket Data API v2 (`leaderboard` + `activity` 30д + `positions CLOSED` + `REDEEMABLE_LOST` + `dead OPEN <=$0.02`, `sort_by=TIMESTAMP`; фильтр копируемых BUY >= $200 >= 5 за 30д).",
        f"> Проверено уникальных кандидатов: **{stats_summary['evaluated']}** | Прошли жёсткие фильтры: **{stats_summary['passed']}** | В шорт-листе: **{len(shortlist)}**.",
        "",
        "### Распределение шорт-листа по категориям",
        " | ".join(f"**{k}**: {v}" for k, v in cat_counts.most_common()),
        "",
        "### Причины отсева на аудите",
        ", ".join(f"`{k}`: {v}" for k, v in stats_summary["reject_top"]),
        "",
        "---",
        "",
        f"## Полный ранжированный шорт-лист ({len(shortlist)} кандидатов)",
        "",
        "| # | Ник / Короткий адрес | Полный адрес | Категория | Сделок 30д (посл.) | Закр. (WR%) | Реал. PnL | ROI об. | Ср. вход | Мед. срок | Сделок/д | Вердикт |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    for idx, w in enumerate(shortlist, start=1):
        tag = " ★" if w.is_currently_tracked else ""
        lines.append(
            f"| {idx} | **{w.display_name}**{tag} (`{w.short_addr}`) | `{w.address}` | {w.category} | "
            f"{w.trades_30d} ({w.last_trade_date}) | {w.closed_markets} ({w.win_rate_pct:.0f}%) | "
            f"${w.realized_pnl_usd:,.0f} | {w.roi_pct:+.1f}% | ${w.avg_entry_price:.2f} | "
            f"{_format_horizon(w.median_horizon_hours)} | {w.orders_per_day:.1f}/д | {w.verdict} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## Сбалансированный Топ-12 (для быстрого ручного отбора)",
            "",
            "| # | Ник / Адрес | Категория | Сделок 30д (посл.) | Закр. (WR%) | Реал. PnL | ROI об. | Ср. вход | Мед. срок | Сделок/д | Комментарий |",
            "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
    )

    for idx, w in enumerate(top12, start=1):
        lines.append(
            f"| {idx} | **{w.display_name}** (`{w.address}`) | {w.category} | "
            f"{w.trades_30d} ({w.last_trade_date}) | {w.closed_markets} ({w.win_rate_pct:.0f}%) | "
            f"${w.realized_pnl_usd:,.0f} | {w.roi_pct:+.1f}% | ${w.avg_entry_price:.2f} | "
            f"{_format_horizon(w.median_horizon_hours)} | {w.orders_per_day:.1f}/д | {w.verdict} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## Аудит 5 текущих отслеживаемых кошельков `sim_poly_copy`",
            "",
            "| Кошелёк | Адрес | Категория | Сделок 30д (посл.) | Закр. (WR%) | Реал. PnL (90д) | ROI об. | Ср. вход | Мед. срок | Статус фильтра |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|---|",
        ]
    )

    for w in sorted(current_audited, key=lambda x: x.days_since_last_trade):
        st = "ПРОШЁЛ" if not w.reject_reason else f"отклонён (`{w.reject_reason}`)"
        lines.append(
            f"| **{w.display_name}** | `{w.address}` | {w.category} | "
            f"{w.trades_30d} ({w.last_trade_date}) | {w.closed_markets} ({w.win_rate_pct:.0f}%) | "
            f"${w.realized_pnl_usd:,.0f} | {w.roi_pct:+.1f}% | ${w.avg_entry_price:.2f} | "
            f"{_format_horizon(w.median_horizon_hours)} | {st} |"
        )

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return csv_path, md_path


async def main() -> None:
    t0 = time.time()
    now_ts = int(t0)
    out_dir = Path(__file__).resolve().parent.parent / "data"

    async with AsyncDataClient(concurrency=14) as client:
        pool = await harvest_seed_wallets(client)
        print(f"[2/3] Auditing {len(pool)} wallets (trades 30d + CLOSED + REDEEMABLE_LOST)...", flush=True)

        audited: list[AuditedWallet] = []
        batch_size = 40
        for i in range(0, len(pool), batch_size):
            batch = pool[i : i + batch_size]
            res = await asyncio.gather(*(evaluate_seed(client, s, now_ts) for s in batch))
            audited.extend(res)
            passed_so_far = sum(1 for w in audited if not w.reject_reason)
            print(
                f"      Progress: {len(audited)}/{len(pool)} evaluated | passed={passed_so_far} ({time.time() - t0:.1f}s)",
                flush=True,
            )

    passed = [w for w in audited if not w.reject_reason]
    current_audited = [w for w in audited if w.is_currently_tracked]
    reject_counts = Counter(w.reject_reason.split("_")[0] for w in audited if w.reject_reason)

    shortlist = select_balanced_shortlist(passed, target=40)
    top12 = select_balanced_top12(shortlist)

    stats_summary = {
        "evaluated": len(audited),
        "passed": len(passed),
        "shortlist_len": len(shortlist),
        "reject_top": reject_counts.most_common(12),
    }

    csv_path, md_path = write_outputs(shortlist, top12, current_audited, stats_summary, out_dir)
    print(f"[3/3] Done in {time.time() - t0:.1f}s!", flush=True)
    print(f"      Passed={len(passed)} / {len(audited)}, Shortlist={len(shortlist)}, Top12={len(top12)}", flush=True)
    print(f"      CSV: {csv_path}", flush=True)
    print(f"      MD : {md_path}", flush=True)
    print(f"      Cat mix: {dict(Counter(w.category for w in shortlist))}", flush=True)
    print(f"      Rejects: {reject_counts.most_common(10)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
