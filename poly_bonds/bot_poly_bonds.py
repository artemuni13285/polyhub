"""sim_poly_bonds — Stage 2 isolated Paper-mode Settlement Bonds bot entry point."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv

from src.bond_verifier import VertexBondVerifier
from src.config import BondsConfig
from src.db import BondsDB
from src.engine import BondsEngine
from src.polymarket_api import PolymarketBondsClient

load_dotenv()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    stream=sys.stdout,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger("sim_poly_bonds")


async def run_forever() -> None:
    cfg_path = Path(os.getenv("CONFIG_PATH", "/app/config.json"))
    cfg = BondsConfig.from_file(cfg_path)

    logger.info(
        "Starting sim_poly_bonds | mode=%s | bank=$%.2f | db=%s | scan=%ds | window=[%.3f..%.3f] | min_roi=%.2f%% | vertex=%s@%s",
        cfg.execution_mode,
        cfg.initial_balance_usd,
        cfg.db_path,
        cfg.scan_interval_seconds,
        cfg.min_price,
        cfg.max_price,
        cfg.min_net_roi * 100.0,
        cfg.vertex.model,
        cfg.vertex.location,
    )

    db = BondsDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=cfg.initial_balance_usd)
    acct = await db.check_accounting()
    logger.info(
        "SQLite WAL ready | cash=$%.2f | open=$%.2f | accounting_ok=%s",
        acct["cash_usd"],
        acct["open_cost_usd"],
        acct["accounting_ok"],
    )

    api = PolymarketBondsClient()
    await api.start()
    verifier = VertexBondVerifier(cfg.vertex)
    logger.info(
        "Vertex AI 2-stage verifier (Search Grounding + Lawyer): %s (model=%s, fallbacks=%s, loc=%s)",
        verifier.status_detail,
        cfg.vertex.model,
        ",".join(cfg.vertex.fallback_models) or "-",
        cfg.vertex.location,
    )

    geo = await api.check_geoblock()
    logger.info("Geoblock preflight: blocked=%s country=%s", geo.get("blocked"), geo.get("country"))

    engine = BondsEngine(cfg=cfg, db=db, api=api, verifier=verifier)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    cycle_num = 0
    try:
        while not stop_event.is_set():
            cycle_num += 1
            try:
                res = await engine.run_cycle()
                logger.info(
                    "Cycle #%d done | status=%s | mkts=%s | pre=%s | sports_unprop=%s | before_dl=%s | book_ok=%s | verif_live=%s | approved=%s | opened=%s | win_closed=%s | stops=%s | early=%s | acct_ok=%s | 429=%s | %sms",
                    cycle_num,
                    res.get("status"),
                    res.get("markets_scanned", 0),
                    res.get("prefilter_candidates", 0),
                    res.get("sports_unproposed_rejected", 0),
                    res.get("before_deadline_rejected", 0),
                    res.get("book_passed_candidates", 0),
                    res.get("verifications_live", 0),
                    res.get("verifications_approved", 0),
                    res.get("opened_positions", 0),
                    res.get("window_closed_recheck", 0),
                    res.get("dispute_stops", 0),
                    res.get("early_exits", 0),
                    res.get("accounting_ok"),
                    res.get("http_429_count", 0),
                    res.get("duration_ms", 0),
                )
            except Exception as exc:
                logger.exception("Unhandled cycle #%d exception: %s", cycle_num, exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(cfg.scan_interval_seconds))
            except asyncio.TimeoutError:
                pass
    finally:
        logger.info("Shutting down sim_poly_bonds cleanly...")
        await verifier.aclose()
        await api.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(run_forever())
