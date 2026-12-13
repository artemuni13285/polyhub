#!/usr/bin/env python3
"""Polymarket Copy-Trading Wallet Candidate Scanner (Data API v2).

Collects profitable wallets from Polymarket Data API v2 leaderboards, inspects
their recent trades and positions, strictly rejects scalpers/bots, arbitrageurs/MMs,
high-probability bond farmers, small-history wallets, and book-moving mega-whales,
and outputs Top-15 candidates to console and candidates.md.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.polymarket_api import PolymarketAPIError, PolymarketClient

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SHORT_CRYPTO_RE = re.compile(
    r"(updown-(?:5m|15m|1h)|up-or-down|5m-|15m-|bitcoin up or down|ethereum up or down|solana up or down|xrp up or down)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class LeaderboardSeed:
    address: str
    user_name: str
    pnl: float
    volume: float
    categories: set[str]


@dataclass(slots=True)
class CandidateReport:
    address: str
    user_name: str
    profile_url: str
    pnl_usd: float
    volume_usd: float
    roi_pct: float
    trades_analyzed: int
    orders_analyzed: int
    trades_per_day: float
    raw_fills_per_day: float
    unique_markets: int
    avg_entry_price: float
    weighted_entry_price: float
    avg_trade_usd: float
    two_sided_pct: float
    copyable_signals_pct: float
    short_crypto_pct: float
    categories: str
    score: float


def _short_label(name: str, address: str) -> str:
    clean = (name or "").strip()
    if not clean or clean.lower().startswith(address.lower()[:12]):
        return f"{address[:6]}...{address[-4:]}"
    return clean[:24]


def _aggregate_orders(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group rapid partial fills of the same (token_id, side) within a 5s window into logical orders."""
    grouped: dict[tuple[str, str, int], dict[str, Any]] = {}
    for t in trades:
        token_id = str(t.get("token_id") or "")
        side = str(t.get("side") or "").upper()
        ts = int(t.get("timestamp") or 0)
        bucket = ts // 5
        key = (token_id, side, bucket)
        size = float(t.get("size") or 0.0)
        price = float(t.get("price") or 0.0)
        usdc = float(t.get("usdc_size") or 0.0)
        if usdc <= 0.0 and size > 0.0 and price > 0.0:
            usdc = size * price

        if key not in grouped:
            grouped[key] = {
                "token_id": token_id,
                "condition_id": str(t.get("condition_id") or ""),
                "side": side,
                "timestamp": ts,
                "usdc_size": usdc,
                "shares": size,
                "price_weighted_sum": price * usdc if usdc > 0 else price,
                "price_weight": usdc if usdc > 0 else 1.0,
                "slug": str(t.get("slug") or ""),
                "title": str(t.get("title") or ""),
            }
        else:
            rec = grouped[key]
            rec["usdc_size"] += usdc
            rec["shares"] += size
            rec["price_weighted_sum"] += price * (usdc if usdc > 0 else 1.0)
            rec["price_weight"] += usdc if usdc > 0 else 1.0
            rec["timestamp"] = max(rec["timestamp"], ts)

    orders: list[dict[str, Any]] = []
    for rec in grouped.values():
        w = rec["price_weight"]
        rec["price"] = rec["price_weighted_sum"] / w if w > 0 else 0.0
        orders.append(rec)
    return orders


async def collect_seed_wallets(
    api: PolymarketClient,
    min_pnl: float,
    min_volume: float,
    max_pool: int,
) -> list[LeaderboardSeed]:
    """Harvest diverse profitable traders from Data API v2 leaderboards."""
    seeds: dict[str, LeaderboardSeed] = {}

    queries: list[tuple[str, str, int]] = [
        ("month", "overall", 3),   # 3 pages x 50 = 150
        ("week", "overall", 2),    # 2 pages x 50 = 100
        ("month", "politics", 2),
        ("month", "sports", 2),
        ("month", "economics", 1),
        ("month", "culture", 1),
        ("month", "finance", 1),
        ("month", "tech", 1),
        ("month", "crypto", 1),
    ]

    for period, category, pages in queries:
        cursor: str | None = None
        for _ in range(pages):
            try:
                items, next_cursor = await api.get_leaderboard(
                    time_period=period,
                    category=category,
                    order_by="pnl",
                    limit=50,
                    cursor=cursor,
                )
            except PolymarketAPIError as exc:
                print(f"[warn] leaderboard {period}/{category} failed: {exc}", file=sys.stderr)
                break

            for row in items:
                addr = str(row.get("user_id") or "").strip().lower()
                if not addr.startswith("0x") or len(addr) != 42:
                    continue
                pnl = float(row.get("pnl") or 0.0)
                volume = float(row.get("volume") or 0.0)
                if pnl < min_pnl or volume < min_volume:
                    continue
                user_name = str(row.get("user_name") or "").strip()
                if addr not in seeds:
                    seeds[addr] = LeaderboardSeed(
                        address=addr,
                        user_name=user_name,
                        pnl=pnl,
                        volume=volume,
                        categories={category},
                    )
                else:
                    existing = seeds[addr]
                    existing.categories.add(category)
                    # Keep monthly overall / highest observed pnl & volume
                    if period == "month" and category == "overall":
                        existing.pnl = pnl
                        existing.volume = volume
                    elif pnl > existing.pnl:
                        existing.pnl = pnl
                        existing.volume = max(existing.volume, volume)
                    if user_name and not existing.user_name:
                        existing.user_name = user_name

            if not next_cursor:
                break
            cursor = next_cursor

    # Sort pool by ROI-adjusted PnL so we inspect a rich set (not only mega-whales)
    pool = list(seeds.values())
    pool.sort(key=lambda s: s.pnl, reverse=True)
    return pool[:max_pool]


async def evaluate_wallet(
    api: PolymarketClient,
    seed: LeaderboardSeed,
    sem: asyncio.Semaphore,
    args: argparse.Namespace,
    now_ts: int,
) -> tuple[CandidateReport | None, str]:
    """Fetch wallet activity & positions and evaluate against strict copy-trading filters."""
    async with sem:
        try:
            trades, _ = await api.get_user_activity(
                user=seed.address,
                activity_type="TRADE",
                limit=500,
            )
            open_pos, _ = await api.get_user_positions(
                user=seed.address,
                status="OPEN",
                limit=500,
            )
            closed_pos, _ = await api.get_user_positions(
                user=seed.address,
                status="CLOSED",
                limit=500,
            )
        except PolymarketAPIError:
            return None, "api_error"

    if not trades:
        return None, "no_trades"

    # Recency check: must have traded within max_inactive_days
    timestamps = [int(t.get("timestamp") or 0) for t in trades if int(t.get("timestamp") or 0) > 0]
    if not timestamps:
        return None, "no_timestamps"
    newest_ts = max(timestamps)
    oldest_ts = min(timestamps)
    if (now_ts - newest_ts) > args.max_inactive_days * 86400:
        return None, "inactive_recently"

    # Unique markets across OPEN positions, CLOSED positions, and recent trades
    market_ids: set[str] = set()
    cond_to_tokens: dict[str, set[str]] = defaultdict(set)

    for p in open_pos + closed_pos:
        cid = str(p.get("condition_id") or "").lower()
        tid = str(p.get("token_id") or "")
        if cid:
            market_ids.add(cid)
            if tid:
                cond_to_tokens[cid].add(tid)

    buy_trades: list[dict[str, Any]] = []
    short_crypto_count = 0
    for t in trades:
        cid = str(t.get("condition_id") or "").lower()
        tid = str(t.get("token_id") or "")
        side = str(t.get("side") or "").upper()
        slug = str(t.get("slug") or "")
        title = str(t.get("title") or "")
        if cid:
            market_ids.add(cid)
        if SHORT_CRYPTO_RE.search(slug) or SHORT_CRYPTO_RE.search(title):
            short_crypto_count += 1
        if side == "BUY":
            buy_trades.append(t)
            if cid and tid:
                cond_to_tokens[cid].add(tid)

    unique_markets = len(market_ids)
    if unique_markets < args.min_markets:
        return None, f"few_markets(<{args.min_markets})"

    if len(buy_trades) < 10:
        return None, "too_few_buys"

    # Short-timeframe crypto market filter (5m / 15m up-or-down bots)
    short_crypto_pct = (short_crypto_count / len(trades)) * 100.0
    if short_crypto_pct > args.max_short_crypto_pct:
        return None, "short_crypto_scalper"

    # Logical order aggregation (handles order book partial fills cleanly)
    orders = _aggregate_orders(trades)
    buy_orders = [o for o in orders if o["side"] == "BUY" and o["price"] > 0.0 and o["usdc_size"] > 0.0]
    if len(buy_orders) < 5:
        return None, "too_few_buy_orders"

    # Frequency calculation (trades/day)
    span_sec = max(newest_ts - oldest_ts, 0)
    if len(trades) >= 400 and span_sec < 86400:
        # Hit 500-trade cap inside less than 1 day -> definitely high-frequency
        span_days = max(span_sec / 86400.0, 0.01)
    else:
        span_days = max(span_sec / 86400.0, 1.0)

    orders_per_day = len(orders) / span_days
    raw_fills_per_day = len(trades) / span_days

    if orders_per_day > args.max_trades_per_day or raw_fills_per_day > args.max_trades_per_day * 3.0:
        return None, f"too_frequent(>{args.max_trades_per_day}/day)"

    # Two-sided market ratio (arbitrageurs / market-makers buying both Yes & No)
    buy_cond_tokens: dict[str, set[str]] = defaultdict(set)
    for t in buy_trades:
        cid = str(t.get("condition_id") or "").lower()
        tid = str(t.get("token_id") or "")
        if cid and tid:
            buy_cond_tokens[cid].add(tid)

    pos_two_sided = sum(1 for toks in cond_to_tokens.values() if len(toks) >= 2)
    pos_two_sided_pct = (pos_two_sided / len(cond_to_tokens) * 100.0) if cond_to_tokens else 0.0

    buy_two_sided = sum(1 for toks in buy_cond_tokens.values() if len(toks) >= 2)
    buy_two_sided_pct = (buy_two_sided / len(buy_cond_tokens) * 100.0) if buy_cond_tokens else 0.0

    two_sided_pct = max(pos_two_sided_pct, buy_two_sided_pct)
    if two_sided_pct > args.max_two_sided_pct:
        return None, f"two_sided_mm(>{args.max_two_sided_pct}%)"

    # Average BUY entry price (reject bond farmers > $0.90)
    buy_prices = [o["price"] for o in buy_orders]
    buy_usdc_vals = [o["usdc_size"] for o in buy_orders]
    total_buy_usdc = sum(buy_usdc_vals)
    avg_entry_price = sum(buy_prices) / len(buy_prices)
    weighted_entry_price = (
        sum(p * u for p, u in zip(buy_prices, buy_usdc_vals)) / total_buy_usdc
        if total_buy_usdc > 0
        else avg_entry_price
    )

    if avg_entry_price > args.max_avg_price or weighted_entry_price > args.max_avg_price:
        return None, f"bond_farmer(avg_price>{args.max_avg_price:.2f})"
    if avg_entry_price < args.min_avg_price:
        return None, f"penny_gambler(avg_price<{args.min_avg_price:.2f})"

    # Average trade size (reject mega-whales moving orderbook > $25,000, and tiny noise)
    all_order_usdc = [o["usdc_size"] for o in orders if o["usdc_size"] > 0.0]
    avg_trade_usd = sum(all_order_usdc) / len(all_order_usdc) if all_order_usdc else 0.0
    raw_usdc_vals = [
        float(t.get("usdc_size") or 0.0) or (float(t.get("size") or 0.0) * float(t.get("price") or 0.0))
        for t in trades
    ]
    raw_avg_usd = sum(raw_usdc_vals) / len(raw_usdc_vals) if raw_usdc_vals else 0.0

    if avg_trade_usd > args.max_avg_trade_usd or raw_avg_usd > args.max_avg_trade_usd:
        return None, f"mega_whale(avg>${args.max_avg_trade_usd:,.0f})"
    if avg_trade_usd < args.min_avg_trade_usd:
        return None, f"too_small(avg<${args.min_avg_trade_usd:,.0f})"

    # Copyable signal quality: % of raw BUY fills matching our bot's >= $200 & [$0.10, $0.88] filter
    copyable_buys = 0
    for t in buy_trades:
        p = float(t.get("price") or 0.0)
        u = float(t.get("usdc_size") or 0.0) or (float(t.get("size") or 0.0) * p)
        if u >= 200.0 and 0.10 <= p <= 0.88:
            copyable_buys += 1
    copyable_signals_pct = (copyable_buys / len(buy_trades)) * 100.0 if buy_trades else 0.0
    if copyable_buys < 3:
        return None, "few_copyable_signals(<3_ge_$200)"

    roi_pct = (seed.pnl / seed.volume) * 100.0 if seed.volume > 0 else 0.0

    # Composite ranking score favoring profitable, high-ROI, moderate-size, clean directional wallets
    pnl_score = math.log10(max(seed.pnl, 1.0)) * 20.0
    roi_score = min(max(roi_pct, 0.0), 60.0) * 0.7
    diversity_score = min(unique_markets, 200) * 0.12
    clean_bonus = max(0.0, 15.0 - two_sided_pct) * 0.8
    # Prefer sweet-spot avg entry [0.25, 0.75] and sweet-spot size [$500, $10,000]
    price_sweet = 10.0 if 0.25 <= avg_entry_price <= 0.75 else 4.0
    size_sweet = 10.0 if 400.0 <= avg_trade_usd <= 12000.0 else 5.0
    cadence_sweet = 8.0 if 0.5 <= orders_per_day <= 12.0 else 3.0
    copyable_bonus = min(copyable_signals_pct, 80.0) * 0.15

    score = (
        pnl_score
        + roi_score
        + diversity_score
        + clean_bonus
        + price_sweet
        + size_sweet
        + cadence_sweet
        + copyable_bonus
    )

    display_cats = ",".join(sorted(c for c in seed.categories if c != "overall") or ["overall"])

    return (
        CandidateReport(
            address=seed.address,
            user_name=_short_label(seed.user_name, seed.address),
            profile_url=f"https://polymarket.com/profile/{seed.address}",
            pnl_usd=seed.pnl,
            volume_usd=seed.volume,
            roi_pct=roi_pct,
            trades_analyzed=len(trades),
            orders_analyzed=len(orders),
            trades_per_day=orders_per_day,
            raw_fills_per_day=raw_fills_per_day,
            unique_markets=unique_markets,
            avg_entry_price=avg_entry_price,
            weighted_entry_price=weighted_entry_price,
            avg_trade_usd=avg_trade_usd,
            two_sided_pct=two_sided_pct,
            copyable_signals_pct=copyable_signals_pct,
            short_crypto_pct=short_crypto_pct,
            categories=display_cats,
            score=score,
        ),
        "accepted",
    )


def format_markdown(
    candidates: list[CandidateReport],
    total_scanned: int,
    total_accepted: int,
    rejections: Counter[str],
    args: argparse.Namespace,
) -> str:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [
        "# Polymarket Copy-Trading Candidates (Top-15)",
        "",
        f"Дата сканирования: **{now_str}**  ",
        f"Проанализировано кошельков из лидербордов Data API v2: **{total_scanned}** | "
        f"Прошло жёсткий отбор: **{total_accepted}** (показаны Топ-{len(candidates)})",
        "",
        "## Критерии фильтрации",
        f"- Частота сделок (логических ордеров): **<= {args.max_trades_per_day:.0f}/день** "
        f"(и доля 5m/15m крипто-рынков <= {args.max_short_crypto_pct:.0f}%)",
        f"- Доля «двусторонних» рынков (Yes+No / MM / арбитраж): **<= {args.max_two_sided_pct:.0f}%**",
        f"- Средняя цена покупки: **${args.min_avg_price:.2f} .. ${args.max_avg_price:.2f}** (отсев «верняков» > $0.90)",
        f"- Количество уникальных рынков (открытых + закрытых): **>= {args.min_markets}**",
        f"- Средний размер сделки: **${args.min_avg_trade_usd:,.0f} .. ${args.max_avg_trade_usd:,.0f}**",
        f"- Активность за последние **{args.max_inactive_days} дней** и >= 3 сигнала >= $200 в коридоре [$0.10, $0.88]",
        "",
        "## Топ-15 кандидатов",
        "",
        "| # | Ник | Адрес | Профиль | PnL (мес.) | ROI | Сделок (в день) | Рынков | Ср. цена входа | Ср. сделка | Двустор. рынки | Категории |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    for idx, c in enumerate(candidates, start=1):
        lines.append(
            f"| {idx} | `{c.user_name}` | `{c.address}` | [Профиль]({c.profile_url}) | "
            f"${c.pnl_usd:,.0f} | {c.roi_pct:.1f}% | "
            f"{c.orders_analyzed} ({c.trades_per_day:.1f}/д) | {c.unique_markets} | "
            f"${c.avg_entry_price:.3f} | ${c.avg_trade_usd:,.0f} | "
            f"{c.two_sided_pct:.1f}% | {c.categories} |"
        )

    lines.extend(
        [
            "",
            "## Статистика отсева",
            "",
            "| Причина отсева | Кол-во |",
            "|---|---:|",
        ]
    )
    for reason, cnt in rejections.most_common():
        lines.append(f"| `{reason}` | {cnt} |")

    if candidates:
        lines.extend(
            [
                "",
                "## Пример добавления выбранных кошельков в `config.json`",
                "",
                "```json",
                '"tracked_wallets": [',
            ]
        )
        for c in candidates[:5]:
            lines.append(f'  {{"address": "{c.address}", "label": "{c.user_name}", "is_active": true}},')
        if lines[-1].endswith(","):
            lines[-1] = lines[-1][:-1]
        lines.extend(["]", "```", ""])

    return "\n".join(lines)


def print_console_table(
    candidates: list[CandidateReport],
    total_scanned: int,
    rejections: Counter[str],
) -> None:
    print("\n" + "=" * 134)
    print(f"POLYMARKET WALLET SCANNER — TOP-{len(candidates)} CANDIDATES (scanned={total_scanned})")
    print("=" * 134)
    header = (
        f"{'#':>2}  {'Label':<20}  {'Address':<42}  {'PnL($)':>10}  {'ROI':>6}  "
        f"{'Ord/d':>6}  {'Mkts':>4}  {'AvgPx':>6}  {'AvgSz($)':>9}  {'2Side':>6}  {'Cats':<12}"
    )
    print(header)
    print("-" * 134)
    for idx, c in enumerate(candidates, start=1):
        print(
            f"{idx:>2}  {c.user_name:<20.20}  {c.address:<42}  {c.pnl_usd:>10,.0f}  "
            f"{c.roi_pct:>5.1f}%  {c.trades_per_day:>6.1f}  {c.unique_markets:>4}  "
            f"${c.avg_entry_price:>5.3f}  ${c.avg_trade_usd:>8,.0f}  "
            f"{c.two_sided_pct:>5.1f}%  {c.categories:<12.12}"
        )
    print("=" * 134)
    print("\nОтсев кандидатов:")
    for reason, cnt in rejections.most_common():
        print(f"  - {reason}: {cnt}")


async def run_scanner(args: argparse.Namespace) -> list[CandidateReport]:
    now_ts = int(time.time())
    async with PolymarketClient(timeout=20.0, max_retries=2) as api:
        print("Собираем пул прибыльных кошельков с Polymarket Data API v2...")
        seeds = await collect_seed_wallets(
            api=api,
            min_pnl=args.min_pnl,
            min_volume=args.min_volume,
            max_pool=args.max_pool,
        )
        print(f"Собрано уникальных кошельков в пул: {len(seeds)}. Запускаем глубокий анализ...")

        sem = asyncio.Semaphore(args.concurrency)
        tasks = [evaluate_wallet(api, s, sem, args, now_ts) for s in seeds]
        results = await asyncio.gather(*tasks)

    accepted: list[CandidateReport] = []
    rejections: Counter[str] = Counter()
    for report, status in results:
        if report is not None:
            accepted.append(report)
        else:
            rejections[status] += 1

    accepted.sort(key=lambda c: c.score, reverse=True)
    top_n = accepted[: args.top]

    print_console_table(top_n, len(seeds), rejections)

    out_path = Path(args.output)
    out_path.write_text(
        format_markdown(top_n, len(seeds), len(accepted), rejections, args),
        encoding="utf-8",
    )
    print(f"\nСохранено в {out_path.resolve()} (всего подошло: {len(accepted)}, показано: {len(top_n)})")
    return top_n


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Сканер качественных кошельков-кандидатов Polymarket для копитрейдинга"
    )
    p.add_argument("--top", type=int, default=15, help="Количество топ-кандидатов (по умолч. 15)")
    p.add_argument("--max-pool", type=int, default=260, help="Макс. число кошельков для проверки")
    p.add_argument("--concurrency", type=int, default=8, help="Параллельность HTTP-запросов")
    p.add_argument("--min-pnl", type=float, default=3000.0, help="Мин. PnL на лидерборде ($)")
    p.add_argument("--min-volume", type=float, default=15000.0, help="Мин. объём на лидерборде ($)")
    p.add_argument("--max-trades-per-day", type=float, default=25.0, help="Макс. сделок в день")
    p.add_argument("--max-two-sided-pct", type=float, default=15.0, help="Макс. доля двусторонних рынков (%%)")
    p.add_argument("--max-avg-price", type=float, default=0.90, help="Макс. средняя цена покупки")
    p.add_argument("--min-avg-price", type=float, default=0.08, help="Мин. средняя цена покупки")
    p.add_argument("--min-markets", type=int, default=30, help="Мин. число уникальных рынков")
    p.add_argument("--max-avg-trade-usd", type=float, default=25000.0, help="Макс. средний размер сделки ($)")
    p.add_argument("--min-avg-trade-usd", type=float, default=150.0, help="Мин. средний размер сделки ($)")
    p.add_argument("--max-short-crypto-pct", type=float, default=25.0, help="Макс. доля 5m/15m крипто-рынков (%%)")
    p.add_argument("--max-inactive-days", type=int, default=14, help="Макс. дней с последней сделки")
    p.add_argument("--output", type=str, default="candidates.md", help="Файл для сохранения Markdown-таблицы")
    return p


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    asyncio.run(run_scanner(args))


if __name__ == "__main__":
    main()
