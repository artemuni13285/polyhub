from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import signal
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import CryptoBotConfig, load_config
from src.db import CryptoDB, utc_now_iso
from src.deribit_client import (
    AssetMarketData,
    DeribitBinanceClient,
    DeribitMaintenanceError,
    MarketDataError,
)
from src.market_parser import (
    MarketType,
    ParsedCryptoMarket,
    check_already_touched,
    parse_crypto_market,
)
from src.orderbook import calc_crypto_net_bid_price, get_mid_price, simulate_sell_vwap
from src.polymarket_api import (
    PolymarketAPIError,
    PolymarketCryptoClient,
    RawCryptoMarket,
    extract_candidate_markets_from_events,
    resolve_position_from_sources,
)
from src.pricing_engine import PricingResult, calc_effective_sigma, price_parsed_market
from src.sizing import (
    SideEvaluation,
    classify_position_direction,
    compute_effective_equity,
    evaluate_side_entry,
    pick_best_side,
)
from src.telegram_bot import TelegramCryptoNotifier

logger = logging.getLogger("poly_crypto")

_CRYPTO_MENTION_RE = re.compile(r"\b(?:bitcoin|btc|ethereum|eth|ether|solana|sol)\b", re.IGNORECASE)


@dataclass(slots=True)
class PricedCandidate:
    raw: RawCryptoMarket
    parsed: ParsedCryptoMarket
    asset_data: AssetMarketData
    pricing: PricingResult
    best_eval: SideEvaluation | None = None
    best_token_id: str = ""


class PolyCryptoBot:
    """Paper-mode Polymarket Crypto Options bot comparing Deribit IV probabilities vs Polymarket CLOB."""

    def __init__(self, cfg: CryptoBotConfig) -> None:
        self.cfg = cfg
        self.db = CryptoDB(cfg.db_path)
        self.poly = PolymarketCryptoClient(
            timeout=cfg.http_timeout_seconds,
            clob_concurrency=cfg.clob_concurrency,
        )
        self.market_data = DeribitBinanceClient(
            timeout=cfg.http_timeout_seconds,
            cache_ttl_seconds=float(cfg.deribit_cache_ttl_seconds),
            rv_cache_ttl_seconds=float(cfg.rv_cache_ttl_seconds),
        )
        self.tg = TelegramCryptoNotifier(cfg.telegram)

        self._trade_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._consecutive_api_errors: int = 0
        self._geoblock: dict[str, Any] = {"blocked": True, "ip": "unknown", "country": "unknown", "region": ""}
        # (condition_id, action) -> last_logged_monotonic
        self._skip_cooldown: dict[tuple[str, str], float] = {}

    async def start_clients(self, connect_db: bool = True) -> None:
        if connect_db:
            await self.db.connect()
            await self.db.init_bot_state(self.cfg.bot_id, self.cfg.initial_balance_usd)
            acc = await self.db.check_accounting(self.cfg.bot_id)
            await self.db.set_meta(self.cfg.bot_id, "accounting_ok", "1" if acc["accounting_ok"] else "0")
        await self.poly.start()
        await self.market_data.start()
        await self.tg.start()

    async def close_clients(self) -> None:
        await self.tg.close()
        await self.market_data.close()
        await self.poly.close()
        await self.db.close()

    def _should_log_skip(self, condition_id: str, action: str) -> bool:
        now = time.monotonic()
        key = (condition_id.lower(), action)
        prev = self._skip_cooldown.get(key)
        if prev is not None and (now - prev) < self.cfg.skip_log_cooldown_seconds:
            return False
        self._skip_cooldown[key] = now
        # Prune stale entries periodically
        if len(self._skip_cooldown) > 4000:
            cutoff = now - self.cfg.skip_log_cooldown_seconds
            self._skip_cooldown = {k: ts for k, ts in self._skip_cooldown.items() if ts >= cutoff}
        return True

    @staticmethod
    def _asset_expiry_key(asset: str, end_date_str: str) -> tuple[str, str]:
        return (str(asset or "").strip().upper(), str(end_date_str or "").strip()[:10])

    @staticmethod
    def _parse_end_date_utc(end_date_str: str | None) -> datetime | None:
        raw = str(end_date_str or "").strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    @classmethod
    def _build_open_risk_maps(
        cls,
        open_positions: list[dict[str, Any]],
    ) -> tuple[set[str], Counter[tuple[str, str]], dict[str, float]]:
        open_cids: set[str] = set()
        asset_expiry_counts: Counter[tuple[str, str]] = Counter()
        direction_exp: dict[str, float] = {"BULLISH": 0.0, "BEARISH": 0.0}
        for p in open_positions:
            cid = str(p.get("condition_id") or "").lower()
            if cid:
                open_cids.add(cid)
            ae_key = cls._asset_expiry_key(str(p.get("asset") or ""), str(p.get("end_date") or ""))
            if ae_key[0] and ae_key[1]:
                asset_expiry_counts[ae_key] += 1
            direction = classify_position_direction(str(p.get("market_type") or ""), str(p.get("side") or ""))
            if direction in direction_exp:
                direction_exp[direction] += float(p.get("cost_usd") or 0.0)
        return open_cids, asset_expiry_counts, direction_exp

    async def compute_portfolio_snapshot(self, fetch_mtm_mid: bool = False) -> dict[str, Any]:
        state = await self.db.get_bot_state(self.cfg.bot_id)
        if state is None:
            raise RuntimeError("Bot state missing")
        open_positions = await self.db.get_open_positions(self.cfg.bot_id)

        positions_cost = sum(float(p["cost_usd"]) for p in open_positions)
        positions_mid = positions_cost
        if fetch_mtm_mid and open_positions:
            async def _mark(p: dict[str, Any]) -> float:
                fallback = float(p["entry_vwap"])
                try:
                    book = await self.poly.get_orderbook(str(p["token_id"]))
                    mid = get_mid_price(book, fallback_price=fallback)
                except Exception:
                    mid = fallback
                return float(p["shares"]) * mid

            vals = await asyncio.gather(*(_mark(p) for p in open_positions))
            positions_mid = sum(vals)

        cash_usd = float(state["cash_usd"])
        realized_equity = cash_usd + positions_cost
        mtm_mid_equity = cash_usd + positions_mid
        effective_equity = compute_effective_equity(
            cash_usd,
            positions_cost,
            positions_mid if fetch_mtm_mid else None,
        )
        initial_bal = float(state["initial_balance_usd"])
        peak_equity = max(float(state["peak_equity_usd"]), realized_equity)
        daily_start = float(state["daily_start_equity_usd"])

        if peak_equity > float(state["peak_equity_usd"]) + 1e-6:
            await self.db.update_equity_watermarks(self.cfg.bot_id, peak_equity_usd=peak_equity)

        daily_realized_pnl = realized_equity - daily_start
        daily_realized_pnl_pct = (daily_realized_pnl / daily_start * 100.0) if daily_start > 0 else 0.0
        total_realized_pnl = realized_equity - initial_bal
        realized_drawdown_pct = max(
            0.0,
            ((peak_equity - realized_equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0,
        )
        mtm_drawdown_pct = max(
            0.0,
            ((peak_equity - mtm_mid_equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0,
        )

        return {
            "state": state,
            "open_positions": open_positions,
            "cash_usd": cash_usd,
            "positions_count": len(open_positions),
            "positions_cost": positions_cost,
            "positions_mid_value": positions_mid,
            "realized_equity_usd": realized_equity,
            "mtm_mid_equity_usd": mtm_mid_equity,
            "effective_equity_usd": effective_equity,
            "peak_equity_usd": peak_equity,
            "daily_start_equity_usd": daily_start,
            "daily_realized_pnl_usd": daily_realized_pnl,
            "daily_realized_pnl_pct": daily_realized_pnl_pct,
            "total_realized_pnl_usd": total_realized_pnl,
            "realized_drawdown_pct": realized_drawdown_pct,
            "mtm_drawdown_pct": mtm_drawdown_pct,
        }

    # ------------------------------------------------------------------
    # Core Scan Cycle (every 300s)
    # ------------------------------------------------------------------
    async def run_scan_cycle_once(self, *, dry_run: bool = False) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        skip_counts: Counter[str] = Counter()
        parsed_by_type: Counter[str] = Counter()
        parsed_by_asset: Counter[str] = Counter()
        pending_skips: list[dict[str, Any]] = []

        if not dry_run:
            state = await self.db.get_bot_state(self.cfg.bot_id)
            if state is None:
                state = await self.db.init_bot_state(self.cfg.bot_id, self.cfg.initial_balance_usd)
            if not bool(state["is_active"]):
                logger.info(
                    "Бот на паузе (%s) — скан пропущен.",
                    state.get("pause_reason") or "manual",
                )
                return {"skipped_paused": True, "pause_reason": state.get("pause_reason")}

        # 1. Fetch Deribit options surface + index + Binance spot cross-check for BTC/ETH/SOL
        asset_data_map: dict[str, AssetMarketData] = {}
        maintenance_assets: list[str] = []
        hard_error_assets: list[str] = []

        async def _load_asset(asset: str) -> None:
            try:
                asset_data_map[asset] = await self.market_data.fetch_asset_market_data(
                    asset,
                    max_feed_divergence_pct=self.cfg.max_feed_divergence_pct,
                    force_refresh=dry_run,
                    now_utc=now_utc,
                )
            except DeribitMaintenanceError as exc:
                maintenance_assets.append(asset)
                logger.warning("Deribit maintenance для %s: %s", asset, exc)
            except MarketDataError as exc:
                hard_error_assets.append(asset)
                logger.warning("Ошибка загрузки Deribit/Binance для %s: %s", asset, exc)

        await asyncio.gather(*(_load_asset(a) for a in self.cfg.assets))
        if not asset_data_map:
            if maintenance_assets and not hard_error_assets:
                logger.warning(
                    "Deribit на плановом техобслуживании (system_maintenance, code 11051) для %s — "
                    "скан пропущен без срабатывания Kill-Switch; возобновление автоматическое.",
                    ",".join(sorted(maintenance_assets)),
                )
                return {
                    "skipped_maintenance": True,
                    "maintenance_assets": sorted(maintenance_assets),
                }
            raise MarketDataError("All Deribit/Binance asset market data requests failed")

        for sym, ad in sorted(asset_data_map.items()):
            iv7 = f"{ad.atm_iv_7d*100:.1f}%" if ad.atm_iv_7d is not None else "n/a"
            rv7 = (
                f"{ad.rv_7d*100:.1f}%({ad.rv_source})"
                if ad.rv_7d is not None
                else f"n/a({ad.rv_source or 'fallback_iv_atm'})"
            )
            sig7_val = (
                calc_effective_sigma(
                    ad.atm_iv_7d,
                    rv_7d=ad.rv_7d,
                    rv_cap_multiplier=self.cfg.rv_cap_multiplier,
                    min_iv=self.cfg.min_iv,
                    max_iv=self.cfg.max_iv,
                )
                if ad.atm_iv_7d is not None
                else None
            )
            sig7 = f"{sig7_val*100:.1f}%" if sig7_val is not None else "n/a"
            div_s = f"{ad.divergence_pct*100:.3f}%" if ad.divergence_pct is not None else "n/a"
            logger.info(
                "MarketData %s | Deribit=$%.2f Binance=%s (div=%s, feed_ok=%s) | options=%d expiries=%d "
                "ATM_IV_7d=%s RV_7d=%s sigma_7d=%s",
                sym,
                ad.deribit_spot,
                f"${ad.binance_spot:.2f}" if ad.binance_spot is not None else "N/A",
                div_s,
                ad.feed_ok,
                ad.options_count,
                ad.expiries_count,
                iv7,
                rv7,
                sig7,
            )

        # 2. Fetch active Polymarket crypto events and flatten to binary Yes/No markets
        raw_events = await self.poly.fetch_active_crypto_events()
        raw_markets = extract_candidate_markets_from_events(raw_events)

        # Current portfolio state & open positions
        if dry_run:
            effective_equity = self.cfg.initial_balance_usd
            cash_usd = self.cfg.initial_balance_usd
            total_exp = 0.0
            asset_exp: dict[str, float] = {}
            open_cids: set[str] = set()
            open_asset_expiry_counts: Counter[tuple[str, str]] = Counter()
            direction_exp: dict[str, float] = {"BULLISH": 0.0, "BEARISH": 0.0}
            open_positions_count = 0
        else:
            snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
            effective_equity = float(snap["effective_equity_usd"])
            cash_usd = float(snap["cash_usd"])
            total_exp, asset_exp = await self.db.get_exposure_summary(self.cfg.bot_id)
            open_positions = snap["open_positions"]
            open_cids, open_asset_expiry_counts, direction_exp = self._build_open_risk_maps(open_positions)
            open_positions_count = len(open_positions)

        # 3. Parse markets, apply feed-divergence / already-touched / Deribit IV pricing
        clob_candidates: list[PricedCandidate] = []
        relevant_markets_count = 0

        for rm in raw_markets:
            mentions_supported = bool(
                _CRYPTO_MENTION_RE.search(rm.question) or _CRYPTO_MENTION_RE.search(rm.event_title)
            )
            if not mentions_supported:
                continue
            relevant_markets_count += 1

            if rm.condition_id.lower() in open_cids:
                continue

            outcome = parse_crypto_market(
                question=rm.question,
                end_date_raw=rm.end_date_raw,
                event_title=rm.event_title,
                slug=rm.event_slug,
                group_item_title=rm.group_item_title,
                now_utc=now_utc,
                min_hours_to_expiry=self.cfg.min_hours_to_expiry,
                max_days_to_expiry=self.cfg.max_days_to_expiry,
                allowed_assets=self.cfg.assets,
            )
            if not outcome.ok or outcome.parsed is None:
                act = outcome.skip_action or "SKIP_PARSE"
                skip_counts[act] += 1
                pending_skips.append(
                    {
                        "priority": 1 if act == "SKIP_PARSE" else 0,
                        "action": act,
                        "condition_id": rm.condition_id,
                        "question": rm.question,
                        "asset": "",
                        "market_type": "",
                        "strike_label": "",
                        "end_date": rm.end_date_raw or "",
                        "note": outcome.reason,
                    }
                )
                continue

            parsed = outcome.parsed
            parsed_by_type[parsed.market_type.value] += 1
            parsed_by_asset[parsed.asset] += 1

            # Max 1 open strike per (asset, expiry_date) to eliminate correlated strike ladders
            ae_key = self._asset_expiry_key(parsed.asset, parsed.end_date_utc.strftime("%Y-%m-%d"))
            if (
                self.cfg.max_open_positions_per_asset_expiry > 0
                and open_asset_expiry_counts.get(ae_key, 0) >= self.cfg.max_open_positions_per_asset_expiry
            ):
                skip_counts["SKIP_STRIKE_CAP"] += 1
                pending_skips.append(
                    {
                        "priority": 5,
                        "action": "SKIP_STRIKE_CAP",
                        "condition_id": rm.condition_id,
                        "question": rm.question,
                        "asset": parsed.asset,
                        "market_type": parsed.market_type.value,
                        "strike_label": parsed.strike_label,
                        "end_date": parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "note": (
                            f"asset_expiry_strike_cap ({ae_key[0]} {ae_key[1]} "
                            f">= {self.cfg.max_open_positions_per_asset_expiry})"
                        ),
                    }
                )
                continue

            ad = asset_data_map.get(parsed.asset)
            if ad is None or not ad.feed_ok:
                skip_counts["SKIP_FEED_DIVERGENCE"] += 1
                pending_skips.append(
                    {
                        "priority": 5,
                        "action": "SKIP_FEED_DIVERGENCE",
                        "condition_id": rm.condition_id,
                        "question": rm.question,
                        "asset": parsed.asset,
                        "market_type": parsed.market_type.value,
                        "strike_label": parsed.strike_label,
                        "end_date": parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "spot_price": ad.deribit_spot if ad else None,
                        "note": ad.feed_note if ad else "missing_asset_data",
                    }
                )
                continue

            if parsed.market_type in (MarketType.ONE_TOUCH_UP, MarketType.ONE_TOUCH_DOWN):
                touched, touch_reason = check_already_touched(
                    parsed,
                    spot_price=ad.deribit_spot,
                    buffer_pct=self.cfg.already_touched_buffer_pct,
                )
                if not touched and ad.binance_spot is not None and ad.binance_spot > 0.0:
                    touched, touch_reason = check_already_touched(
                        parsed,
                        spot_price=ad.binance_spot,
                        buffer_pct=self.cfg.already_touched_buffer_pct,
                    )
                if touched:
                    skip_counts["SKIP_ALREADY_TOUCHED"] += 1
                    pending_skips.append(
                        {
                            "priority": 4,
                            "action": "SKIP_ALREADY_TOUCHED",
                            "condition_id": rm.condition_id,
                            "question": rm.question,
                            "asset": parsed.asset,
                            "market_type": parsed.market_type.value,
                            "strike_label": parsed.strike_label,
                            "end_date": parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "spot_price": ad.binance_spot or ad.deribit_spot,
                            "note": touch_reason,
                        }
                    )
                    continue

            pricing = price_parsed_market(
                parsed,
                ad.surface,
                now_utc=now_utc,
                min_iv=self.cfg.min_iv,
                max_iv=self.cfg.max_iv,
                max_front_expiry_fallback_days=self.cfg.max_front_expiry_fallback_days,
                one_touch_atm_iv_weight=self.cfg.one_touch_atm_iv_weight,
                rv_7d=ad.rv_7d,
                rv_cap_multiplier=self.cfg.rv_cap_multiplier,
                binance_spot=ad.binance_spot,
                deribit_spot=ad.deribit_spot,
                max_feed_divergence_pct=self.cfg.max_feed_divergence_pct,
            )
            if not pricing.ok or pricing.prob_yes is None or pricing.prob_no is None or pricing.iv_used is None:
                act = pricing.skip_action or "SKIP_IV_UNAVAILABLE"
                skip_counts[act] += 1
                pending_skips.append(
                    {
                        "priority": 4,
                        "action": act,
                        "condition_id": rm.condition_id,
                        "question": rm.question,
                        "asset": parsed.asset,
                        "market_type": parsed.market_type.value,
                        "strike_label": parsed.strike_label,
                        "end_date": parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "spot_price": ad.deribit_spot,
                        "note": pricing.reason,
                    }
                )
                continue

            # Fast pre-filter for extreme deep-OTM/deep-ITM markets where Gamma indicative prices are far outside [0.12, 0.88]
            if rm.gamma_yes_price is not None and rm.gamma_no_price is not None:
                both_extreme = (
                    (rm.gamma_yes_price < 0.05 or rm.gamma_yes_price > 0.95)
                    and (rm.gamma_no_price < 0.05 or rm.gamma_no_price > 0.95)
                )
                indicative_edge = max(
                    pricing.prob_yes - rm.gamma_yes_price,
                    pricing.prob_no - rm.gamma_no_price,
                )
                if both_extreme and indicative_edge < self.cfg.min_edge * 0.5:
                    skip_counts["SKIP_FILTER"] += 1
                    continue

            clob_candidates.append(
                PricedCandidate(
                    raw=rm,
                    parsed=parsed,
                    asset_data=ad,
                    pricing=pricing,
                )
            )

        # 4. Fetch CLOB orderbooks for BOTH YES and NO tokens of all candidate markets
        token_ids_to_fetch: list[str] = []
        for cand in clob_candidates:
            token_ids_to_fetch.append(cand.raw.yes_token_id)
            token_ids_to_fetch.append(cand.raw.no_token_id)

        books_by_token: dict[str, dict[str, Any] | None] = {}

        async def _fetch_book(tid: str) -> None:
            try:
                books_by_token[tid] = await self.poly.get_orderbook(tid)
            except PolymarketAPIError as exc:
                logger.debug("CLOB /book error for %s: %s", tid[:16], exc)
                books_by_token[tid] = None

        await asyncio.gather(*(_fetch_book(tid) for tid in set(token_ids_to_fetch)))

        # 5. Evaluate YES and NO sides for each candidate
        eligible_candidates: list[PricedCandidate] = []
        for cand in clob_candidates:
            assert cand.pricing.prob_yes is not None and cand.pricing.prob_no is not None
            cur_asset_exp = asset_exp.get(cand.parsed.asset, 0.0)
            mtype_str = cand.parsed.market_type.value
            yes_dir = classify_position_direction(mtype_str, "YES")
            no_dir = classify_position_direction(mtype_str, "NO")
            yes_eval = evaluate_side_entry(
                side="YES",
                asset=cand.parsed.asset,
                book=books_by_token.get(cand.raw.yes_token_id),
                p_side=cand.pricing.prob_yes,
                current_equity_usd=effective_equity,
                cash_usd=cash_usd,
                current_asset_exposure_usd=cur_asset_exp,
                current_total_exposure_usd=total_exp,
                cfg=self.cfg,
                market_type=mtype_str,
                current_direction_exposure_usd=direction_exp.get(yes_dir, 0.0),
                current_open_positions_count=open_positions_count,
            )
            no_eval = evaluate_side_entry(
                side="NO",
                asset=cand.parsed.asset,
                book=books_by_token.get(cand.raw.no_token_id),
                p_side=cand.pricing.prob_no,
                current_equity_usd=effective_equity,
                cash_usd=cash_usd,
                current_asset_exposure_usd=cur_asset_exp,
                current_total_exposure_usd=total_exp,
                cfg=self.cfg,
                market_type=mtype_str,
                current_direction_exposure_usd=direction_exp.get(no_dir, 0.0),
                current_open_positions_count=open_positions_count,
            )
            best = pick_best_side(yes_eval, no_eval)
            cand.best_eval = best
            cand.best_token_id = cand.raw.yes_token_id if best.side == "YES" else cand.raw.no_token_id

            if best.eligible:
                eligible_candidates.append(cand)
            else:
                skip_counts[best.action] += 1
                should_queue = (
                    best.action != "SKIP_EDGE"
                    or (best.net_edge is not None and best.net_edge >= self.cfg.skip_edge_log_threshold)
                )
                if should_queue:
                    prio_map = {
                        "SKIP_DIRECTION_CAP": 6,
                        "SKIP_ASSET_CAP": 6,
                        "SKIP_SUSPECT_EDGE": 6,
                        "SKIP_SPREAD": 5,
                        "SKIP_LIQUIDITY": 4,
                        "SKIP_EDGE": 3,
                        "SKIP_EXPOSURE": 3,
                        "SKIP_FILTER": 2,
                    }
                    pending_skips.append(
                        {
                            "priority": prio_map.get(best.action, 2),
                            "action": best.action,
                            "condition_id": cand.raw.condition_id,
                            "question": cand.raw.question,
                            "asset": cand.parsed.asset,
                            "market_type": cand.parsed.market_type.value,
                            "strike_label": cand.parsed.strike_label,
                            "end_date": cand.parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "side": best.side,
                            "token_id": cand.best_token_id,
                            "spot_price": cand.asset_data.deribit_spot,
                            "iv_used": cand.pricing.iv_used,
                            "model_prob": best.p_side,
                            "market_vwap": best.vwap,
                            "net_edge": best.net_edge,
                            "size_usd": best.size_usd,
                            "note": best.reason,
                        }
                    )

        # Rank best opportunities by net_edge descending
        eligible_candidates.sort(key=lambda c: float(c.best_eval.net_edge or 0.0) if c.best_eval else 0.0, reverse=True)

        opened_trades: list[dict[str, Any]] = []
        skipped_logged = 0

        if not dry_run:
            async with self._trade_lock:
                state = await self.db.get_bot_state(self.cfg.bot_id)
                if state and bool(state["is_active"]):
                    snap_now = await self.compute_portfolio_snapshot(fetch_mtm_mid=True)
                    effective_equity = float(snap_now["effective_equity_usd"])
                    mtm_drawdown_pct = float(snap_now["mtm_drawdown_pct"])
                    cash_usd = float(snap_now["cash_usd"])
                    total_exp, asset_exp = await self.db.get_exposure_summary(self.cfg.bot_id)
                    _, open_asset_expiry_counts, direction_exp = self._build_open_risk_maps(
                        snap_now["open_positions"]
                    )
                    open_positions_count = len(snap_now["open_positions"])

                    mtm_stop_limit_pct = float(self.cfg.mtm_drawdown_stop_pct) * 100.0
                    mtm_blocked = mtm_stop_limit_pct > 0.0 and mtm_drawdown_pct >= mtm_stop_limit_pct - 1e-9
                    if mtm_blocked:
                        logger.warning(
                            "SOFT MTM STOP: плавающая просадка %.2f%% >= %.1f%% "
                            "(mtm=$%.2f, peak=$%.2f, eff_eq=$%.2f) — новые входы временно заблокированы",
                            mtm_drawdown_pct,
                            mtm_stop_limit_pct,
                            snap_now["mtm_mid_equity_usd"],
                            snap_now["peak_equity_usd"],
                            effective_equity,
                        )
                        skip_counts["SKIP_MTM_STOP"] += len(eligible_candidates)

                    for cand in ([] if mtm_blocked else eligible_candidates):
                        if len(opened_trades) >= self.cfg.max_new_trades_per_cycle:
                            break
                        if await self.db.has_open_position_for_condition(self.cfg.bot_id, cand.raw.condition_id):
                            continue
                        assert cand.best_eval is not None and cand.pricing.iv_used is not None and cand.pricing.forward_used is not None

                        ae_key = self._asset_expiry_key(
                            cand.parsed.asset, cand.parsed.end_date_utc.strftime("%Y-%m-%d")
                        )
                        if (
                            self.cfg.max_open_positions_per_asset_expiry > 0
                            and open_asset_expiry_counts.get(ae_key, 0)
                            >= self.cfg.max_open_positions_per_asset_expiry
                        ):
                            skip_counts["SKIP_STRIKE_CAP"] += 1
                            pending_skips.append(
                                {
                                    "priority": 6,
                                    "action": "SKIP_STRIKE_CAP",
                                    "condition_id": cand.raw.condition_id,
                                    "question": cand.raw.question,
                                    "asset": cand.parsed.asset,
                                    "market_type": cand.parsed.market_type.value,
                                    "strike_label": cand.parsed.strike_label,
                                    "end_date": cand.parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "side": cand.best_eval.side,
                                    "token_id": cand.best_token_id,
                                    "spot_price": cand.asset_data.deribit_spot,
                                    "iv_used": cand.pricing.iv_used,
                                    "model_prob": cand.best_eval.p_side,
                                    "market_vwap": cand.best_eval.vwap,
                                    "net_edge": cand.best_eval.net_edge,
                                    "note": f"recheck:asset_expiry_strike_cap ({ae_key[0]} {ae_key[1]})",
                                }
                            )
                            continue

                        # Fresh CLOB book re-check before paper execution
                        fresh_book = await self.poly.get_orderbook(cand.best_token_id)
                        cur_asset_exp = asset_exp.get(cand.parsed.asset, 0.0)
                        mtype_str = cand.parsed.market_type.value
                        cand_dir = classify_position_direction(mtype_str, cand.best_eval.side)
                        final_eval = evaluate_side_entry(
                            side=cand.best_eval.side,
                            asset=cand.parsed.asset,
                            book=fresh_book,
                            p_side=cand.best_eval.p_side,
                            current_equity_usd=effective_equity,
                            cash_usd=cash_usd,
                            current_asset_exposure_usd=cur_asset_exp,
                            current_total_exposure_usd=total_exp,
                            cfg=self.cfg,
                            market_type=mtype_str,
                            current_direction_exposure_usd=direction_exp.get(cand_dir, 0.0),
                            current_open_positions_count=open_positions_count,
                        )
                        if (
                            not final_eval.eligible
                            or final_eval.vwap is None
                            or final_eval.effective_price is None
                            or final_eval.net_edge is None
                        ):
                            skip_counts[final_eval.action] += 1
                            pending_skips.append(
                                {
                                    "priority": 6,
                                    "action": final_eval.action,
                                    "condition_id": cand.raw.condition_id,
                                    "question": cand.raw.question,
                                    "asset": cand.parsed.asset,
                                    "market_type": cand.parsed.market_type.value,
                                    "strike_label": cand.parsed.strike_label,
                                    "end_date": cand.parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "side": final_eval.side,
                                    "token_id": cand.best_token_id,
                                    "spot_price": cand.asset_data.deribit_spot,
                                    "iv_used": cand.pricing.iv_used,
                                    "model_prob": final_eval.p_side,
                                    "market_vwap": final_eval.vwap,
                                    "net_edge": final_eval.net_edge,
                                    "note": f"recheck:{final_eval.reason}",
                                }
                            )
                            continue

                        stake_pct = (final_eval.size_usd / effective_equity * 100.0) if effective_equity > 0 else 0.0
                        iv_atm_s = (
                            f"{cand.pricing.atm_iv_used*100:.1f}%"
                            if cand.pricing.atm_iv_used is not None
                            else "n/a"
                        )
                        rv_7d_s = (
                            f"{cand.pricing.rv_7d_used*100:.1f}%"
                            if cand.pricing.rv_7d_used is not None
                            else "n/a"
                        )
                        note_parts = [
                            f"eff_eq=${effective_equity:.2f}",
                            f"size_pct={stake_pct:.2f}%",
                            f"dir={final_eval.direction}",
                            f"spot={cand.asset_data.deribit_spot:.2f}",
                            f"fwd={cand.pricing.forward_used:.2f}",
                            f"basis={cand.pricing.basis_ratio:.5f}",
                            f"iv_atm={iv_atm_s}",
                            f"rv_7d={rv_7d_s}",
                            f"sigma={cand.pricing.iv_used*100:.1f}%",
                            f"fee=clob_v2({self.cfg.fee_schedule_rate:.2f})",
                            f"spr={final_eval.spread:.3f}" if final_eval.spread is not None else "spr=-",
                            f"depth=${final_eval.depth_usd:.0f}",
                            f"t={cand.parsed.hours_to_expiry:.1f}h",
                        ]
                        if cand.pricing.barrier_iv_raw is not None:
                            note_parts.append(f"iv_wing={cand.pricing.barrier_iv_raw*100:.1f}%")

                        pos_id, cash_after = await self.db.open_position_and_log_buy(
                            bot_id=self.cfg.bot_id,
                            event_slug=cand.raw.event_slug,
                            condition_id=cand.raw.condition_id,
                            question=cand.raw.question,
                            asset=cand.parsed.asset,
                            market_type=cand.parsed.market_type.value,
                            strike_low=cand.parsed.strike_low,
                            strike_high=cand.parsed.strike_high,
                            strike_label=cand.parsed.strike_label,
                            end_date=cand.parsed.end_date_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            spot_at_entry=cand.asset_data.deribit_spot,
                            forward_at_entry=cand.pricing.forward_used,
                            iv_at_entry=cand.pricing.iv_used,
                            side=final_eval.side,
                            token_id=cand.best_token_id,
                            shares=final_eval.shares,
                            entry_vwap=final_eval.vwap,
                            effective_price=final_eval.effective_price,
                            model_prob=final_eval.p_side,
                            edge_at_entry=final_eval.net_edge,
                            cost_usd=final_eval.size_usd,
                            fee_usd=final_eval.fee_usd,
                            note=";".join(note_parts),
                        )

                        cash_usd = cash_after
                        total_exp += final_eval.size_usd
                        asset_exp[cand.parsed.asset] = cur_asset_exp + final_eval.size_usd
                        open_asset_expiry_counts[ae_key] += 1
                        open_positions_count += 1
                        if final_eval.direction in direction_exp:
                            direction_exp[final_eval.direction] += final_eval.size_usd

                        trade_info = {
                            "position_id": pos_id,
                            "asset": cand.parsed.asset,
                            "market_type": cand.parsed.market_type.value,
                            "strike_label": cand.parsed.strike_label,
                            "side": final_eval.side,
                            "direction": final_eval.direction,
                            "model_prob": round(final_eval.p_side, 4),
                            "vwap": round(final_eval.vwap, 4),
                            "net_edge": round(final_eval.net_edge, 4),
                            "iv_atm": round(cand.pricing.atm_iv_used, 4)
                            if cand.pricing.atm_iv_used is not None
                            else None,
                            "rv_7d": round(cand.pricing.rv_7d_used, 4)
                            if cand.pricing.rv_7d_used is not None
                            else None,
                            "sigma": round(cand.pricing.iv_used, 4),
                            "iv": round(cand.pricing.iv_used, 4),
                            "effective_equity_usd": round(effective_equity, 2),
                            "size_usd": round(final_eval.size_usd, 2),
                            "size_pct": round(stake_pct, 2),
                            "shares": round(final_eval.shares, 4),
                        }
                        opened_trades.append(trade_info)

                        logger.info(
                            "BUY #%d | %s %s %s [%s/%s] | spot=$%.2f iv_atm=%s rv_7d=%s sigma=%.1f%% | "
                            "model=%.1f%% vs vwap=%.3f (eff=%.3f) edge=+%.2f%% | "
                            "eff_eq=$%.2f size=$%.2f (%.2f%%) fee=$%.2f shares=%.2f cash=$%.2f",
                            pos_id,
                            cand.parsed.asset,
                            cand.parsed.market_type.value,
                            cand.parsed.strike_label,
                            final_eval.side,
                            final_eval.direction,
                            cand.asset_data.deribit_spot,
                            iv_atm_s,
                            rv_7d_s,
                            cand.pricing.iv_used * 100.0,
                            final_eval.p_side * 100.0,
                            final_eval.vwap,
                            final_eval.effective_price,
                            final_eval.net_edge * 100.0,
                            effective_equity,
                            final_eval.size_usd,
                            stake_pct,
                            final_eval.fee_usd,
                            final_eval.shares,
                            cash_after,
                        )

                        await self.tg.notify_buy(
                            asset=cand.parsed.asset,
                            market_type=cand.parsed.market_type.value,
                            strike_label=cand.parsed.strike_label,
                            side=final_eval.side,
                            spot=cand.asset_data.deribit_spot,
                            iv=cand.pricing.iv_used,
                            model_prob=final_eval.p_side,
                            vwap=final_eval.vwap,
                            net_edge=final_eval.net_edge,
                            size_usd=final_eval.size_usd,
                            shares=final_eval.shares,
                            cash_after=cash_after,
                        )

                # Write prioritized deduplicated SKIP_* logs
                pending_skips.sort(key=lambda x: (-int(x.get("priority", 0)), str(x.get("action", ""))))
                for sk in pending_skips:
                    if skipped_logged >= self.cfg.max_skip_logs_per_cycle:
                        break
                    cid = str(sk.get("condition_id") or "")
                    act = str(sk.get("action") or "SKIP_FILTER")
                    if cid and not self._should_log_skip(cid, act):
                        continue
                    await self.db.log_skip(
                        bot_id=self.cfg.bot_id,
                        action=act,
                        condition_id=cid,
                        question=str(sk.get("question") or ""),
                        asset=str(sk.get("asset") or ""),
                        market_type=str(sk.get("market_type") or ""),
                        strike_label=str(sk.get("strike_label") or ""),
                        end_date=str(sk.get("end_date") or ""),
                        side=str(sk.get("side") or ""),
                        token_id=str(sk.get("token_id") or ""),
                        spot_price=sk.get("spot_price"),
                        iv_used=sk.get("iv_used"),
                        model_prob=sk.get("model_prob"),
                        market_vwap=sk.get("market_vwap"),
                        net_edge=sk.get("net_edge"),
                        size_usd=sk.get("size_usd"),
                        note=str(sk.get("note") or ""),
                    )
                    skipped_logged += 1

                acc = await self.db.check_accounting(self.cfg.bot_id)
                await self.db.set_meta(self.cfg.bot_id, "accounting_ok", "1" if acc["accounting_ok"] else "0")
                await self.db.set_meta(self.cfg.bot_id, "last_scan_at", utc_now_iso())
        else:
            acc = {"accounting_ok": True}

        assets_telemetry = {
            sym: {
                "deribit_spot": round(ad.deribit_spot, 4),
                "binance_spot": round(ad.binance_spot, 4) if ad.binance_spot is not None else None,
                "divergence_pct": round(ad.divergence_pct * 100.0, 4) if ad.divergence_pct is not None else None,
                "feed_ok": ad.feed_ok,
                "options_count": ad.options_count,
                "expiries_count": ad.expiries_count,
                "atm_iv_7d": round(ad.atm_iv_7d, 4) if ad.atm_iv_7d is not None else None,
                "rv_7d": round(ad.rv_7d, 4) if ad.rv_7d is not None else None,
                "rv_source": ad.rv_source,
                "sigma_7d": round(
                    calc_effective_sigma(
                        ad.atm_iv_7d,
                        rv_7d=ad.rv_7d,
                        rv_cap_multiplier=self.cfg.rv_cap_multiplier,
                        min_iv=self.cfg.min_iv,
                        max_iv=self.cfg.max_iv,
                    ),
                    4,
                )
                if ad.atm_iv_7d is not None
                else None,
            }
            for sym, ad in sorted(asset_data_map.items())
        }

        summary = {
            "scanned_at": utc_now_iso(),
            "events_fetched": len(raw_events),
            "raw_markets_total": len(raw_markets),
            "crypto_markets_found": relevant_markets_count,
            "parsed_total": sum(parsed_by_type.values()),
            "parsed_by_type": dict(parsed_by_type),
            "parsed_by_asset": dict(parsed_by_asset),
            "clob_checked": len(clob_candidates),
            "eligible_count": len(eligible_candidates),
            "opened_count": len(opened_trades),
            "opened_trades": opened_trades,
            "skip_counts": dict(skip_counts),
            "skipped_logged": skipped_logged,
            "accounting_ok": bool(acc.get("accounting_ok", False)),
            "assets": assets_telemetry,
        }

        if not dry_run:
            await self.db.set_meta(
                self.cfg.bot_id,
                "last_scan_summary_json",
                json.dumps(summary, ensure_ascii=False),
            )

        self._consecutive_api_errors = 0
        logger.info(
            "Итог скана | events=%d crypto_mkts=%d parsed=%d %s | clob=%d eligible=%d opened=%d | skips=%s | accounting_ok=%s",
            len(raw_events),
            relevant_markets_count,
            summary["parsed_total"],
            dict(parsed_by_type),
            len(clob_candidates),
            len(eligible_candidates),
            len(opened_trades),
            dict(skip_counts),
            summary["accounting_ok"],
        )
        return summary

    # ------------------------------------------------------------------
    # Two-Circuit Resolver & Early Take-Profit (every 180s)
    # ------------------------------------------------------------------
    async def _maybe_take_profit_position(
        self,
        pos: dict[str, Any],
        now_utc: datetime,
        *,
        asset_data: AssetMarketData | None = None,
    ) -> bool:
        """Close eligible open position early into live CLOB bid using model-based Take-Profit.

        Rules (P1-11):
          - Recompute live model probability `p_model_now` using current spot, forward basis, T_left, and sigma.
          - ONE_TOUCH_UP / ONE_TOUCH_DOWN: eligible strictly when hours_left > take_profit_one_touch_min_hours (24h)
            and not already touched.
          - Trigger strictly when net exit proceeds per share >= p_model_now + take_profit_edge_buffer (+0.02)
            AND net_payout_usd > cost_usd (real net profit after CLOB V2 fee).
        """
        mtype_str = str(pos.get("market_type") or "").strip().upper()
        try:
            mtype = MarketType(mtype_str)
        except ValueError:
            return False

        end_dt = self._parse_end_date_utc(pos.get("end_date"))
        if end_dt is None:
            return False
        hours_left = (end_dt - now_utc).total_seconds() / 3600.0
        if hours_left <= 0.0:
            return False
        if mtype in (MarketType.ONE_TOUCH_UP, MarketType.ONE_TOUCH_DOWN):
            if hours_left <= float(self.cfg.take_profit_one_touch_min_hours):
                return False

        tid = str(pos["token_id"])
        asset = str(pos.get("asset") or "").strip().upper()
        side = str(pos.get("side") or "").strip().upper()
        shares = float(pos["shares"])
        entry_vwap = float(pos["entry_vwap"])
        cost_usd = float(pos["cost_usd"])
        strike_low = float(pos["strike_low"]) if pos.get("strike_low") is not None else 0.0
        strike_high = float(pos["strike_high"]) if pos.get("strike_high") is not None else None
        if shares <= 0.0 or strike_low <= 0.0 or side not in ("YES", "NO") or not asset:
            return False
        if mtype == MarketType.EXPIRY_RANGE and (strike_high is None or strike_high <= strike_low):
            return False

        ad = asset_data
        if ad is None:
            try:
                ad = await self.market_data.fetch_asset_market_data(
                    asset,
                    max_feed_divergence_pct=self.cfg.max_feed_divergence_pct,
                    force_refresh=False,
                    now_utc=now_utc,
                )
            except (DeribitMaintenanceError, MarketDataError) as exc:
                logger.debug("Take-Profit market data unavailable for %s: %s", asset, exc)
                return False
        if ad is None or not ad.feed_ok:
            return False

        parsed = ParsedCryptoMarket(
            asset=asset,
            market_type=mtype,
            strike_low=strike_low,
            strike_high=strike_high,
            end_date_utc=end_dt,
            hours_to_expiry=hours_left,
            strike_label=str(pos.get("strike_label") or ""),
        )
        if mtype in (MarketType.ONE_TOUCH_UP, MarketType.ONE_TOUCH_DOWN):
            touched_d, _ = check_already_touched(parsed, spot_price=ad.deribit_spot, buffer_pct=0.0)
            touched_b = (
                check_already_touched(parsed, spot_price=ad.binance_spot, buffer_pct=0.0)[0]
                if ad.binance_spot is not None and ad.binance_spot > 0.0
                else False
            )
            if touched_d or touched_b:
                return False

        pricing = price_parsed_market(
            parsed,
            ad.surface,
            now_utc=now_utc,
            min_iv=self.cfg.min_iv,
            max_iv=self.cfg.max_iv,
            max_front_expiry_fallback_days=self.cfg.max_front_expiry_fallback_days,
            one_touch_atm_iv_weight=self.cfg.one_touch_atm_iv_weight,
            rv_7d=ad.rv_7d,
            rv_cap_multiplier=self.cfg.rv_cap_multiplier,
            binance_spot=ad.binance_spot,
            deribit_spot=ad.deribit_spot,
            max_feed_divergence_pct=self.cfg.max_feed_divergence_pct,
        )
        if not pricing.ok or pricing.prob_yes is None or pricing.prob_no is None or pricing.iv_used is None:
            return False
        p_model_now = pricing.prob_yes if side == "YES" else pricing.prob_no

        try:
            book = await self.poly.get_orderbook(tid)
        except PolymarketAPIError as exc:
            logger.debug("Take-Profit /book error for %s: %s", tid[:16], exc)
            return False

        sell = simulate_sell_vwap(
            book,
            shares=shares,
            fee_rate=self.cfg.taker_fee_rate,
            fee_schedule_rate=self.cfg.fee_schedule_rate,
            fee_schedule_exponent=self.cfg.fee_schedule_exponent,
        )
        if not sell.ok or sell.vwap is None or sell.best_bid is None:
            return False

        # Must be strictly profitable after exit fee
        if sell.net_payout_usd <= cost_usd + 1e-6:
            return False

        buffer = float(self.cfg.take_profit_edge_buffer)
        net_exit_price = sell.net_payout_usd / shares
        net_best_bid = calc_crypto_net_bid_price(
            sell.best_bid,
            rate=self.cfg.fee_schedule_rate,
            exponent=self.cfg.fee_schedule_exponent,
        )
        threshold = p_model_now + buffer
        if net_exit_price < threshold - 1e-9 or net_best_bid < threshold - 1e-9:
            return False

        iv_atm_s = f"{pricing.atm_iv_used*100:.1f}%" if pricing.atm_iv_used is not None else "n/a"
        rv_7d_s = f"{pricing.rv_7d_used*100:.1f}%" if pricing.rv_7d_used is not None else "n/a"
        trigger_tag = f"model_tp (net_bid={net_exit_price:.3f} >= p_now={p_model_now:.3f}+{buffer:.2f})"
        note = (
            f"early_take_profit:{trigger_tag};best_bid={sell.best_bid:.3f};"
            f"iv_atm={iv_atm_s};rv_7d={rv_7d_s};sigma={pricing.iv_used*100:.1f}%;fee=${sell.fee_usd:.2f}"
        )

        async with self._trade_lock:
            current_open = await self.db.get_open_positions(self.cfg.bot_id)
            if not any(int(p["id"]) == int(pos["id"]) for p in current_open):
                return False
            payout_usd, pnl_usd, cash_after = await self.db.close_position_take_profit(
                bot_id=self.cfg.bot_id,
                position=pos,
                exit_vwap=sell.vwap,
                net_payout_usd=sell.net_payout_usd,
                fee_usd=sell.fee_usd,
                note=note,
            )
            acc = await self.db.check_accounting(self.cfg.bot_id)
            await self.db.set_meta(self.cfg.bot_id, "accounting_ok", "1" if acc["accounting_ok"] else "0")

            logger.info(
                "TAKE_PROFIT #%s | %s %s %s [%s] | entry=%.3f exit_bid_vwap=%.3f (%s) | "
                "payout=$%.2f pnl=%+.2f$ fee=$%.2f | cash=$%.2f | accounting_ok=%s",
                pos["id"],
                pos["asset"],
                mtype_str,
                pos["strike_label"],
                pos["side"],
                entry_vwap,
                sell.vwap,
                trigger_tag,
                payout_usd,
                pnl_usd,
                sell.fee_usd,
                cash_after,
                acc["accounting_ok"],
            )
            await self.tg.notify_resolve(
                asset=str(pos["asset"]),
                strike_label=f"{pos['strike_label']} [TP]",
                side=str(pos["side"]),
                settlement_price=sell.vwap,
                payout_usd=payout_usd,
                pnl_usd=pnl_usd,
                cash_after=cash_after,
            )
        return True

    async def run_resolve_check_once(self) -> int:
        resolved_count = 0
        now_utc = datetime.now(timezone.utc)
        asset_data_cache: dict[str, AssetMarketData | None] = {}
        try:
            open_positions = await self.db.get_open_positions(self.cfg.bot_id)
            if not open_positions:
                return 0

            for pos in open_positions:
                cid = str(pos["condition_id"])
                tid = str(pos["token_id"])
                side = str(pos["side"])

                clob_market: dict[str, Any] | None = None
                gamma_market: dict[str, Any] | None = None
                try:
                    clob_market = await self.poly.get_clob_market(cid)
                except PolymarketAPIError as exc:
                    logger.warning("CLOB /markets/%s error: %s", cid[:16], exc)

                is_res, settlement, note = resolve_position_from_sources(clob_market, None, tid, side)
                if not is_res:
                    try:
                        gamma_market = await self.poly.get_gamma_market_for_resolution(cid)
                    except PolymarketAPIError as exc:
                        logger.warning("Gamma /markets %s error: %s", cid[:16], exc)
                    is_res, settlement, note = resolve_position_from_sources(
                        clob_market, gamma_market, tid, side
                    )

                if not is_res or settlement is None:
                    sym = str(pos.get("asset") or "").strip().upper()
                    if sym and sym not in asset_data_cache:
                        try:
                            asset_data_cache[sym] = await self.market_data.fetch_asset_market_data(
                                sym,
                                max_feed_divergence_pct=self.cfg.max_feed_divergence_pct,
                                force_refresh=False,
                                now_utc=now_utc,
                            )
                        except (DeribitMaintenanceError, MarketDataError) as exc:
                            logger.debug("Take-Profit market data unavailable for %s: %s", sym, exc)
                            asset_data_cache[sym] = None
                    if await self._maybe_take_profit_position(
                        pos,
                        now_utc,
                        asset_data=asset_data_cache.get(sym),
                    ):
                        resolved_count += 1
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
                    acc = await self.db.check_accounting(self.cfg.bot_id)
                    await self.db.set_meta(self.cfg.bot_id, "accounting_ok", "1" if acc["accounting_ok"] else "0")

                    resolved_count += 1
                    logger.info(
                        "RESOLVE #%s | %s %s [%s] | settle=$%.2f payout=$%.2f pnl=%+.2f$ | cash=$%.2f | accounting_ok=%s",
                        pos["id"],
                        pos["asset"],
                        pos["strike_label"],
                        side,
                        settlement,
                        payout_usd,
                        pnl_usd,
                        cash_after,
                        acc["accounting_ok"],
                    )
                    await self.tg.notify_resolve(
                        asset=str(pos["asset"]),
                        strike_label=str(pos["strike_label"]),
                        side=side,
                        settlement_price=settlement,
                        payout_usd=payout_usd,
                        pnl_usd=pnl_usd,
                        cash_after=cash_after,
                    )
        except PolymarketAPIError as exc:
            await self._record_api_error(f"resolve_error: {exc}")
        except Exception as exc:
            logger.exception("Непредвиденная ошибка резолвера: %s", exc)
        return resolved_count

    # ------------------------------------------------------------------
    # Kill-Switch & Accounting Health Check (every 60s)
    # ------------------------------------------------------------------
    async def _record_api_error(self, detail: str) -> None:
        self._consecutive_api_errors += 1
        logger.error(
            "Критическая ошибка API (%d/%d): %s",
            self._consecutive_api_errors,
            self.cfg.kill_switch.max_consecutive_api_errors,
            detail,
        )
        if self._consecutive_api_errors >= self.cfg.kill_switch.max_consecutive_api_errors:
            await self.run_kill_switch_check_once()

    async def run_kill_switch_check_once(self) -> None:
        now_local = datetime.now(self.cfg.tz)
        today_str = now_local.date().isoformat()

        async with self._trade_lock:
            snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
            state = snap["state"]
            realized_equity = float(snap["realized_equity_usd"])

            last_reset = await self.db.get_meta(self.cfg.bot_id, "daily_reset_date")
            if last_reset != today_str:
                if last_reset is not None:
                    await self.db.update_equity_watermarks(self.cfg.bot_id, daily_start_equity_usd=realized_equity)
                    snap = await self.compute_portfolio_snapshot(fetch_mtm_mid=False)
                    state = snap["state"]
                await self.db.set_meta(self.cfg.bot_id, "daily_reset_date", today_str)

            acc = await self.db.check_accounting(self.cfg.bot_id)
            await self.db.set_meta(self.cfg.bot_id, "accounting_ok", "1" if acc["accounting_ok"] else "0")

            if bool(state["is_active"]):
                ks_reason: str | None = None
                daily_loss_limit_usd = -self.cfg.kill_switch.max_daily_loss_pct * float(
                    snap["daily_start_equity_usd"]
                )
                dd_limit = self.cfg.kill_switch.max_drawdown_pct * 100.0

                if snap["daily_realized_pnl_usd"] <= daily_loss_limit_usd + 1e-9:
                    ks_reason = (
                        f"daily_realized_loss ({snap['daily_realized_pnl_usd']:+.2f}$, "
                        f"{snap['daily_realized_pnl_pct']:+.2f}%)"
                    )
                elif snap["realized_drawdown_pct"] >= dd_limit - 1e-9:
                    ks_reason = (
                        f"realized_max_drawdown (-{snap['realized_drawdown_pct']:.2f}% >= {dd_limit:.1f}%)"
                    )
                elif self._consecutive_api_errors >= self.cfg.kill_switch.max_consecutive_api_errors:
                    ks_reason = f"api_errors ({self._consecutive_api_errors} consecutive failures)"
                elif not acc["accounting_ok"]:
                    ks_reason = f"accounting_mismatch (diff=${acc.get('equity_diff_usd', 0)})"

                if ks_reason is not None:
                    await self.db.set_bot_active(self.cfg.bot_id, False, ks_reason)
                    # Reset in-memory API error counter so external resume (TG/Dashboard) gets a fresh budget
                    self._consecutive_api_errors = 0
                    logger.critical("KILL-SWITCH СРАБОТАЛ: %s", ks_reason)
                    await self.tg.notify_kill_switch(
                        reason=ks_reason,
                        realized_equity_usd=snap["realized_equity_usd"],
                        cash_usd=snap["cash_usd"],
                    )
            else:
                # Bot is already paused externally or by Kill-Switch; keep error counter clean for next resume
                self._consecutive_api_errors = 0

    # ------------------------------------------------------------------
    # Main Loops
    # ------------------------------------------------------------------
    async def _scan_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_scan_cycle_once(dry_run=False)
            except (PolymarketAPIError, MarketDataError) as exc:
                await self._record_api_error(f"scan_error: {exc}")
            except Exception as exc:
                logger.exception("Непредвиденная ошибка скана: %s", exc)
                await self._record_api_error(f"scan_unexpected: {exc}")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.scan_interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _resolve_loop(self) -> None:
        while not self._stop_event.is_set():
            await self.run_resolve_check_once()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.resolve_interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _kill_switch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_kill_switch_check_once()
            except Exception as exc:
                logger.exception("Ошибка Kill-Switch цикла: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.kill_switch_interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def run_forever(self) -> None:
        await self.start_clients(connect_db=True)
        try:
            try:
                self._geoblock = await self.poly.check_geoblock()
                logger.info(
                    "Geoblock check: blocked=%s ip=%s country=%s (strict Paper Mode — no real orders)",
                    self._geoblock.get("blocked"),
                    self._geoblock.get("ip"),
                    self._geoblock.get("country"),
                )
            except Exception as exc:
                logger.warning("Geoblock check failed: %s", exc)

            sizing_desc = (
                f"percent {self.cfg.min_position_pct*100:.1f}%..{self.cfg.max_position_pct*100:.1f}% (no USD cap)"
                if self.cfg.sizing_mode == "percent"
                else f"fixed ${self.cfg.min_trade_usd:.0f}..${self.cfg.max_trade_usd:.0f}"
            )
            logger.info(
                "Запуск sim_poly_crypto (Paper Mode, deposit=$%.0f, scan=%ds, resolve=%ds, horizon=%.0fh..%.1fd, "
                "min_edge=%.1f%%, sizing=%s, strike_cap=%d, dir_cap=%.0f%%(min_pos=%d), "
                "rv_cap=%.2fx, max_div=%.2f%%, tp_model=+%.1fpp, fee=clob_v2(%.2f), mtm_stop=%.0f%%)",
                self.cfg.initial_balance_usd,
                self.cfg.scan_interval_seconds,
                self.cfg.resolve_interval_seconds,
                self.cfg.min_hours_to_expiry,
                self.cfg.max_days_to_expiry,
                self.cfg.min_edge * 100.0,
                sizing_desc,
                self.cfg.max_open_positions_per_asset_expiry,
                self.cfg.max_directional_exposure_share * 100.0,
                self.cfg.directional_cap_min_positions,
                self.cfg.rv_cap_multiplier,
                self.cfg.max_feed_divergence_pct * 100.0,
                self.cfg.take_profit_edge_buffer * 100.0,
                self.cfg.fee_schedule_rate,
                self.cfg.mtm_drawdown_stop_pct * 100.0,
            )

            tasks = [
                asyncio.create_task(self._scan_loop(), name="crypto_scan_loop"),
                asyncio.create_task(self._resolve_loop(), name="crypto_resolve_loop"),
                asyncio.create_task(self._kill_switch_loop(), name="crypto_ks_loop"),
            ]
            await self._stop_event.wait()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await self.close_clients()

    def request_stop(self) -> None:
        self._stop_event.set()


def setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _async_main(args: argparse.Namespace) -> int:
    cfg = load_config(config_path=args.config)
    setup_logging(cfg.log_level)
    bot = PolyCryptoBot(cfg)

    if args.dry_run:
        await bot.start_clients(connect_db=False)
        try:
            summary = await bot.run_scan_cycle_once(dry_run=True)
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            return 0
        finally:
            await bot.close_clients()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, bot.request_stop)
        except NotImplementedError:
            pass

    await bot.run_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PolyCrypto Paper-Mode Options Strategy Bot")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--dry-run", action="store_true", help="Run a single read-only scan and print JSON summary")
    args = parser.parse_args(argv)
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
