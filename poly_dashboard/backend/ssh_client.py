from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .registry import BOT_ID_RE, BotRegistry
from .settlement import GammaSettlementCache

logger = logging.getLogger("poly_dashboard.ssh")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_ssh_sync(
    ssh_host: str,
    remote_cmd: str,
    stdin_payload: str | None = None,
    timeout_sec: float = 25.0,
) -> tuple[int, str, str, int]:
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=10",
        ssh_host,
        remote_cmd,
    ]
    creationflags = 0
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags = subprocess.CREATE_NO_WINDOW

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        creationflags=creationflags,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return proc.returncode, proc.stdout, proc.stderr, elapsed_ms


def _run_local_sync(
    _ssh_host: str,
    remote_cmd: str,
    stdin_payload: str | None = None,
    timeout_sec: float = 25.0,
) -> tuple[int, str, str, int]:
    """Execute collector / config command locally on equicore-server (no SSH hop)."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        ["/bin/sh", "-c", remote_cmd],
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
    )
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return proc.returncode, proc.stdout, proc.stderr, elapsed_ms


def get_default_command_runner() -> Callable[..., tuple[int, str, str, int]]:
    mode = os.getenv("POLYHUB_EXEC_MODE", "ssh").strip().lower()
    if mode == "local":
        return _run_local_sync
    return _run_ssh_sync


class TelemetryManager:
    """Manages SSH or local telemetry collection, in-memory cache, periodic background refresh, and safe pause/resume."""

    def __init__(
        self,
        registry: BotRegistry,
        ssh_runner: Callable[..., tuple[int, str, str, int]] | None = None,
        settlement_cache: GammaSettlementCache | None = None,
    ) -> None:
        self.registry = registry
        self._ssh_runner = ssh_runner or get_default_command_runner()
        self._exec_mode = "local" if self._ssh_runner is _run_local_sync else "ssh"
        self._settlement_cache = settlement_cache or GammaSettlementCache()
        self._lock = asyncio.Lock()
        self._snapshot: dict[str, Any] | None = None
        self._last_success_ts: float = 0.0
        self._last_success_at: str | None = None
        self._last_attempt_at: str | None = None
        self._last_error: str | None = None
        self._last_latency_ms: int | None = None
        self._status: str = "connecting"
        self._bg_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        self._stop_event.clear()
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self._background_loop(), name="poly_dashboard_refresher")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._bg_task is not None:
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
            self._bg_task = None

    async def _background_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.refresh(force=True)
            except Exception as exc:
                logger.warning("Background telemetry refresh error: %s", exc)
            interval = self.registry.get_refresh_interval()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def get_ssh_meta(self) -> dict[str, Any]:
        interval = self.registry.get_refresh_interval()
        age_sec = int(max(0.0, time.time() - self._last_success_ts)) if self._last_success_ts > 0 else None
        next_in = max(0, interval - age_sec) if age_sec is not None else 0
        return {
            "host": self.registry.get_ssh_host(),
            "mode": getattr(self, "_exec_mode", "ssh"),
            "status": self._status,
            "last_success_at": self._last_success_at,
            "last_attempt_at": self._last_attempt_at,
            "last_latency_ms": self._last_latency_ms,
            "last_error": self._last_error,
            "cache_age_seconds": age_sec,
            "refresh_interval_seconds": interval,
            "next_refresh_in_seconds": next_in,
        }

    async def get_snapshot(self) -> dict[str, Any]:
        if self._snapshot is None:
            await self.refresh(force=True)
        if self._snapshot is None:
            return {
                "schema_version": "1.0",
                "collected_at": utc_now_iso(),
                "errors": [{"bot_id": "ssh", "error": self._last_error or "No data collected yet"}],
                "summary": {
                    "initial_balance_usd": 0.0,
                    "realized_equity_usd": 0.0,
                    "mtm_equity_usd": 0.0,
                    "cash_usd": 0.0,
                    "open_cost_usd": 0.0,
                    "open_mtm_value_usd": 0.0,
                    "utilization_pct": 0.0,
                    "open_positions_count": 0,
                    "realized_pnl_usd": 0.0,
                    "realized_pnl_pct": 0.0,
                    "unrealized_pnl_usd": 0.0,
                    "unrealized_pnl_pct": 0.0,
                    "win_potential": {"payout_usd": 0.0, "net_profit_usd": 0.0, "roi_pct": 0.0},
                    "active_bots": 0,
                    "total_bots": 0,
                    "allocation": [],
                    "vertex_ai": None,
                },
                "analytics": {"pnl_series": [], "daily_activity": []},
                "bots": [],
                "archived_bots": [],
                "open_positions": [],
                "events": [],
                "system": {"containers": [], "geoblock": {}, "cpu": {}, "ram": {}, "disk": {}, "swap": {}},
                "ssh": self.get_ssh_meta(),
            }

        result = dict(self._snapshot)
        await self._settlement_cache.enrich_snapshot(result)
        result["ssh"] = self.get_ssh_meta()
        return result

    async def refresh(self, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            now = time.time()
            interval = self.registry.get_refresh_interval()
            if not force and self._snapshot is not None and (now - self._last_success_ts) < max(5, interval - 2):
                res = dict(self._snapshot)
                res["ssh"] = self.get_ssh_meta()
                return res

            self._last_attempt_at = utc_now_iso()
            reg_data = self.registry.load()
            ssh_host = str(reg_data.get("ssh_host") or "equicore-server")
            collector_path = str(reg_data.get("collector_remote_path") or "~/sim_bots/hub_collector.py")
            remote_cmd = f"python3 {collector_path} --registry-stdin"
            stdin_payload = json.dumps(reg_data, ensure_ascii=False)

            try:
                rc, stdout, stderr, elapsed_ms = await asyncio.to_thread(
                    self._ssh_runner, ssh_host, remote_cmd, stdin_payload, 25.0
                )
                self._last_latency_ms = elapsed_ms
                if rc != 0:
                    err_msg = (stderr or stdout or f"SSH exit code {rc}").strip()[:400]
                    self._status = "error"
                    self._last_error = err_msg
                    logger.warning("Collector failed (rc=%s): %s", rc, err_msg)
                else:
                    parsed = json.loads(stdout)
                    if not isinstance(parsed, dict) or parsed.get("ok") is False:
                        err_msg = str(parsed.get("error") if isinstance(parsed, dict) else "Invalid JSON payload")
                        self._status = "error"
                        self._last_error = err_msg
                    else:
                        await self._settlement_cache.enrich_snapshot(parsed)
                        self._snapshot = parsed
                        self._last_success_ts = time.time()
                        self._last_success_at = utc_now_iso()
                        self._status = "connected"
                        self._last_error = None
            except subprocess.TimeoutExpired:
                self._status = "error"
                self._last_error = "Таймаут SSH-запроса к equicore-server (25с)"
            except Exception as exc:
                self._status = "error"
                self._last_error = str(exc)

            if self._snapshot is not None:
                res = dict(self._snapshot)
                res["ssh"] = self.get_ssh_meta()
                return res
            return await self.get_snapshot()

    async def toggle_bot(self, bot_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume"):
            raise ValueError("Invalid action; expected pause or resume")
        if not BOT_ID_RE.match(bot_id):
            raise ValueError("Invalid bot_id format")
        bot_cfg = self.registry.get_bot(bot_id)
        if bot_cfg is None:
            raise LookupError(f"Bot '{bot_id}' not found in bots_registry.json")

        reg_data = self.registry.load()
        ssh_host = str(reg_data.get("ssh_host") or "equicore-server")
        collector_path = str(reg_data.get("collector_remote_path") or "~/sim_bots/hub_collector.py")
        remote_cmd = f"python3 {collector_path} --action {action} --bot {bot_id} --registry-stdin"
        stdin_payload = json.dumps(reg_data, ensure_ascii=False)

        async with self._lock:
            rc, stdout, stderr, elapsed_ms = await asyncio.to_thread(
                self._ssh_runner, ssh_host, remote_cmd, stdin_payload, 15.0
            )
            self._last_latency_ms = elapsed_ms
            if rc != 0:
                err_msg = (stderr or stdout or f"SSH exit code {rc}").strip()[:400]
                raise RuntimeError(f"Failed to {action} bot '{bot_id}': {err_msg}")
            parsed = json.loads(stdout)
            if not isinstance(parsed, dict) or not parsed.get("ok"):
                raise RuntimeError(str(parsed.get("error") if isinstance(parsed, dict) else "Unexpected response"))

        # Refresh snapshot immediately so UI gets fresh state
        snapshot = await self.refresh(force=True)
        return {
            "toggle": parsed,
            "snapshot": snapshot,
        }
