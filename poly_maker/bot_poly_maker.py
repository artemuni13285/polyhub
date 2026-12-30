#!/usr/bin/env python3
"""Main daemon entrypoint for sim_poly_maker (strict Paper Mode, $5,000 Liquidity Rewards simulator)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv

from src.config import MakerConfig
from src.db import MakerDB
from src.scanner import PolymarketMakerAPIClient
from src.simulator import MakerEngine
from src.ws_client import ClobMarketWebSocket


def _configure_logging() -> logging.Logger:
    level_name = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    return logging.getLogger("sim_poly_maker")


async def run_service(config_path: Path) -> None:
    logger = _configure_logging()
    load_dotenv(override=False)

    cfg = MakerConfig.from_file(config_path)
    if cfg.execution_mode != "PAPER":
        raise RuntimeError(f"STRICT PAPER ONLY: refusing execution_mode={cfg.execution_mode}")

    logger.info(
        "Starting sim_poly_maker | mode=%s (0 real orders) | basket=%s | bank=$%.2f (up to %d slots, $%.0f-$%.0f/slot) | "
        "offset=%.2fv | unload_wait=%ds | scan=%ds | tick=%ds | db=%s",
        cfg.execution_mode,
        "TIER_A_ONLY" if cfg.scanner.tier_a_only else f"{cfg.tier_a_slots}A+{cfg.tier_b_slots}B",
        cfg.initial_balance_usd,
        cfg.total_slots,
        cfg.slot_capital_usd,
        cfg.max_slot_capital_usd,
        cfg.quoting.spread_offset_ratio,
        cfg.risk.unload_settle_delay_sec,
        cfg.scan_interval_seconds,
        cfg.reward_tick_interval_seconds,
        cfg.db_path,
    )

    db = MakerDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=cfg.initial_balance_usd)
    acct = await db.check_accounting()
    logger.info(
        "SQLite WAL ready | cash=$%.2f | open_inv=$%.2f | realized_pnl=$%+.2f | accounting_ok=%s",
        acct["cash_usd"],
        acct["open_inventory_cost_usd"],
        acct["realized_pnl_usd"],
        acct["accounting_ok"],
    )

    api = PolymarketMakerAPIClient()
    await api.start()

    engine = MakerEngine(cfg=cfg, db=db, api=api)
    ws_client = ClobMarketWebSocket(on_top_update=engine.on_market_top_update)
    engine.attach_ws(ws_client)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    # Initial load + clean epoch anchor + scan before launching loops
    await engine.ensure_tier_a_clean_epoch_meta()
    await engine.load_existing_markets()
    try:
        scan_stats = await engine.run_scan_once()
        markets = await db.get_active_markets()
        for m in markets:
            logger.info(
                "SLOT #%d [%s] %s | cap=$%.0f mid=%.3f v=%.1fc min=%d sh=%d/%d | pool=$%.0f/d comp=$%.0f | est=$%.2f/d | 72h_max=%.1fc(j2c=%d)",
                m["slot_index"],
                m["tier"],
                str(m["question"])[:62],
                float(m.get("slot_capital_usd") or cfg.slot_capital_usd),
                m["midpoint"],
                m["rewards_max_spread"] * 100.0,
                int(m["rewards_min_size"]),
                int(m["our_yes_shares"]),
                int(m["our_no_shares"]),
                m["daily_pool_usd"],
                m["comp_usd_in_zone"],
                m["est_daily_reward_usd"],
                m["max_1h_jump_72h"] * 100.0,
                int(m["jumps_ge_2c_72h"]),
            )
        logger.info(
            "Initial basket ready: %d/%d slots (alloc=$%.2f, idle_cash=$%.2f) | est=$%.2f/day (%.2f%%/mo gross)",
            scan_stats["selected_count"],
            cfg.total_slots,
            scan_stats.get("allocated_capital_usd", 0.0),
            scan_stats.get("idle_cash_reserve_usd", 0.0),
            scan_stats["est_total_daily_usd"],
            (scan_stats["est_total_daily_usd"] * 30.0 / max(1.0, cfg.initial_balance_usd)) * 100.0,
        )
    except Exception as exc:
        logger.exception("Initial market scan failed (will retry on loop): %s", exc)

    ws_task = asyncio.create_task(ws_client.run_forever(), name="maker_ws")

    async def _scanner_loop() -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(cfg.scan_interval_seconds))
                break
            except asyncio.TimeoutError:
                pass
            try:
                await engine.run_scan_once()
            except Exception as exc:
                logger.exception("Periodic 6h scan error: %s", exc)

    async def _reward_tick_loop() -> None:
        # Run first tick shortly after startup (5s) so WS has connected, then every 60s
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5.0)
            return
        except asyncio.TimeoutError:
            pass
        while not stop_event.is_set():
            try:
                t_res = await engine.run_reward_tick_once()
                logger.info(
                    "Tick #%d | quoting=%d/%d | +$%.4f (today=$%.4f) | est=$%.2f/d (%.2f%%/mo) | "
                    "MTM=$%.2f | ws=%s(msgs=%d) | acct_ok=%s | 429=%d 5xx=%d",
                    t_res.get("tick_num", 0),
                    t_res.get("quoting_markets", 0),
                    t_res.get("markets", 0),
                    t_res.get("tick_reward_usd", 0.0),
                    t_res.get("accrued_today_usd", 0.0),
                    t_res.get("est_daily_usd", 0.0),
                    t_res.get("est_monthly_pct", 0.0),
                    t_res.get("mtm_equity_usd", 0.0),
                    "UP" if t_res.get("ws_connected") else "DOWN",
                    t_res.get("ws_messages_total", 0),
                    t_res.get("accounting_ok"),
                    t_res.get("http_429_count", 0),
                    t_res.get("http_5xx_count", 0),
                )
            except Exception as exc:
                logger.exception("Reward tick error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(cfg.reward_tick_interval_seconds))
                break
            except asyncio.TimeoutError:
                pass

    async def _rest_fallback_loop() -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(cfg.rest_fallback_interval_seconds))
                break
            except asyncio.TimeoutError:
                pass
            if ws_client.is_healthy:
                continue
            try:
                mkts = await db.get_active_markets()
                if not mkts:
                    continue
                books = await api.fetch_orderbooks_batch([str(m["yes_token_id"]) for m in mkts])
                for m in mkts:
                    b = books.get(str(m["yes_token_id"]))
                    if b is not None:
                        ws_client.seed_top_from_rest(str(m["yes_token_id"]), b.best_bid, b.best_ask)
                        top = ws_client.get_top(str(m["yes_token_id"]))
                        if top is not None:
                            await engine.on_market_top_update(top)
            except Exception as exc:
                logger.debug("REST fallback poll failed: %s", exc)

    async def _unload_wait_loop() -> None:
        """Ensure 45s UNLOADING_WAIT timers settle promptly even when WS has no ticks."""
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                break
            except asyncio.TimeoutError:
                pass
            if not engine.has_expired_unload_wait():
                continue
            try:
                await engine.check_pending_unloads_once()
            except Exception as exc:
                logger.debug("UNLOADING_WAIT timer check failed: %s", exc)

    scan_task = asyncio.create_task(_scanner_loop(), name="maker_scanner")
    tick_task = asyncio.create_task(_reward_tick_loop(), name="maker_ticks")
    fb_task = asyncio.create_task(_rest_fallback_loop(), name="maker_rest_fb")
    unload_task = asyncio.create_task(_unload_wait_loop(), name="maker_unload_wait")

    try:
        await stop_event.wait()
    finally:
        logger.info("Shutting down sim_poly_maker cleanly...")
        ws_client.stop()
        for t in (scan_task, tick_task, fb_task, unload_task, ws_task):
            t.cancel()
        await asyncio.gather(scan_task, tick_task, fb_task, unload_task, ws_task, return_exceptions=True)
        await api.close()
        await db.close()
        logger.info("sim_poly_maker stopped.")


def main() -> int:
    cfg_path = Path(os.getenv("CONFIG_PATH") or Path(__file__).resolve().parent / "config.json")
    try:
        asyncio.run(run_service(cfg_path))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
