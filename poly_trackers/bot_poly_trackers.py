"""Main daemon entrypoint for sim_poly_trackers (strict Paper Mode, $2,000 bankroll)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from src.config import TrackersConfig
from src.db import TrackersDB
from src.engine import TrackersEngine
from src.tracker_client import TrackersAPIClient

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("poly_trackers")


async def run_daemon() -> None:
    cfg_path = Path(os.getenv("CONFIG_PATH", "/app/config.json"))
    cfg = TrackersConfig.from_file(cfg_path)
    logger.info(
        "Starting sim_poly_trackers (%s) | bank=$%.2f | scan=%ds | recheck=%.1fs | xtracker=%s",
        cfg.execution_mode,
        cfg.initial_balance_usd,
        cfg.scan_interval_seconds,
        cfg.recheck_delay_seconds,
        cfg.xtracker_base_url,
    )

    db = TrackersDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=cfg.initial_balance_usd)

    client = TrackersAPIClient(xtracker_base_url=cfg.xtracker_base_url)
    await client.start()

    engine = TrackersEngine(config=cfg, db=db, client=client)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        while not stop_event.is_set():
            try:
                summary = await engine.run_cycle()
                logger.info(
                    "Cycle done | trackings=%d evaluated=%d stale=%d edge_guard=%d opened=%d recheck_skip=%d tp=%d resolved=%d equity=$%.2f acct_ok=%s 429=%d",
                    summary.get("active_trackings", 0),
                    summary.get("events_evaluated", 0),
                    summary.get("events_stale", 0),
                    summary.get("events_window_edge", 0),
                    summary.get("entries_opened", 0),
                    summary.get("recheck_closed", 0),
                    summary.get("take_profits", 0),
                    summary.get("resolved", 0),
                    float(summary.get("equity_usd", 0.0)),
                    summary.get("accounting_ok", True),
                    int(summary.get("http_429_count", 0)),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Cycle error: %s", exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=cfg.scan_interval_seconds)
            except asyncio.TimeoutError:
                pass
    finally:
        logger.info("Shutting down sim_poly_trackers...")
        await client.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(run_daemon())
