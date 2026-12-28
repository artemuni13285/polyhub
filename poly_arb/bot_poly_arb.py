#!/usr/bin/env python3
"""Main entrypoint for sim_poly_arb (Paper Mode cross-market logical & NegRisk arbitrage bot)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from dotenv import load_dotenv

from src.config import ArbConfig
from src.db import ArbDB
from src.engine import ArbEngine
from src.polymarket_api import PolymarketArbClient
from src.vertex_verifier import VertexPairVerifier


def _configure_logging() -> logging.Logger:
    level_name = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )
    # Prevent verbose httpx URL/header logs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return logging.getLogger("sim_poly_arb")


async def run_service(config_path: Path) -> None:
    logger = _configure_logging()
    load_dotenv(override=False)

    cfg = ArbConfig.from_file(config_path)
    logger.info(
        "Starting sim_poly_arb | mode=%s | bank=$%.2f | db=%s | scan=%ds | discovery=%ds | vertex=%s@%s",
        cfg.execution_mode,
        cfg.initial_balance_usd,
        cfg.db_path,
        cfg.scan_interval_seconds,
        cfg.pair_discovery_interval_seconds,
        cfg.vertex.model,
        cfg.vertex.location,
    )

    db = ArbDB(cfg.db_path, bot_id=cfg.bot_id)
    await db.connect(initial_balance_usd=cfg.initial_balance_usd)
    acct = await db.check_accounting()
    await db.set_meta("accounting_ok", "1" if acct.get("accounting_ok") else "0")
    logger.info(
        "SQLite WAL ready | cash=$%.2f | open=$%.2f | accounting_ok=%s",
        acct.get("cash_usd", 0.0),
        acct.get("open_cost_usd", 0.0),
        acct.get("accounting_ok"),
    )

    api = PolymarketArbClient()
    verifier = VertexPairVerifier(cfg.vertex)
    logger.info(
        "Vertex AI verifier status: %s (model=%s, fallbacks=%s, loc=%s)",
        verifier.status_detail,
        cfg.vertex.model,
        ",".join(cfg.vertex.fallback_models) or "-",
        cfg.vertex.location,
    )

    stop_event = asyncio.Event()

    def _handle_signal(sig_name: str) -> None:
        logger.info("Received %s — shutting down gracefully...", sig_name)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, _handle_signal, sig_name)
            except NotImplementedError:
                pass

    await api.start()
    try:
        try:
            geo = await api.check_geoblock()
            logger.info("Geoblock preflight: blocked=%s country=%s", geo.get("blocked"), geo.get("country"))
        except Exception as exc:
            logger.warning("Geoblock preflight skipped (%s)", type(exc).__name__)

        engine = ArbEngine(cfg=cfg, db=db, api=api, verifier=verifier)
        cycle_num = 0
        while not stop_event.is_set():
            cycle_num += 1
            try:
                summary = await engine.run_once(force_pair_discovery=(cycle_num == 1))
                logger.info(
                    "Cycle #%d done | status=%s | events=%s | negrisk=%s/%s | pairs_confirmed=%s | opened=%s | win_closed=%s | acct_ok=%s | 429=%s | %sms",
                    cycle_num,
                    summary.get("status"),
                    summary.get("events_scanned", 0),
                    summary.get("negrisk_checked", 0),
                    summary.get("negrisk_valid_complete", 0),
                    summary.get("pairs_confirmed_active", 0),
                    summary.get("opened_bundles", 0),
                    summary.get("window_closed_recheck", 0),
                    summary.get("accounting_ok"),
                    summary.get("http_429_count", 0),
                    summary.get("duration_ms", 0),
                )
            except Exception as exc:
                logger.exception("Unhandled error in scan cycle #%d: %s", cycle_num, exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(cfg.scan_interval_seconds))
            except asyncio.TimeoutError:
                continue
    finally:
        await verifier.aclose()
        await api.close()
        await db.close()
        logger.info("sim_poly_arb stopped cleanly.")


def main() -> int:
    cfg_path = Path(os.getenv("CONFIG_PATH") or Path(__file__).resolve().parent / "config.json")
    try:
        asyncio.run(run_service(cfg_path))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
