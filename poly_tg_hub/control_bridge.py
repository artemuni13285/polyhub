#!/usr/bin/env python3
"""Host-side Unix-socket allowlist control bridge for PolyHub & Telegram Hubs.

Security model (P0-3 / P2-8):
- Listens ONLY on a local Unix domain socket (/run/poly_control/control.sock, chmod 0660, dir 0750) — no TCP ports!
- Supports separate per-client HMAC secrets (tg_hub, live_tg_hub, dashboard) with per-client action allowlists.
- Strict allowlist of bot_ids and actions:
  * pause / resume: delegates to /root/sim_bots/hub_collector.py --action <action> --bot <bot_id>
  * toggle_whale (dashboard only): safely updates is_active for an existing tracked wallet in
    poly_copy / live_poly_copy config.json (inode-preserving write + timestamped backup) and SQLite tracked_wallets.
  * docker_status (dashboard only): strictly read-only docker ps/stats filtered to PolyHub containers only.
- NEVER exposes docker restart/exec, secrets, arbitrary file paths, or shell execution.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [poly_control_bridge] %(message)s",
)
logger = logging.getLogger("poly_control_bridge")

SOCKET_PATH = os.getenv("CONTROL_SOCKET_PATH", "/run/poly_control/control.sock")
SECRET_FILE = os.getenv("CONTROL_SECRET_FILE", "/root/sim_bots/poly_tg_hub/.bridge_secret")
LIVE_TG_SECRET_FILE = os.getenv("CONTROL_LIVE_TG_SECRET_FILE", "/root/live_bots/poly_tg_hub/.bridge_secret")
DASHBOARD_SECRET_FILE = os.getenv("CONTROL_DASHBOARD_SECRET_FILE", "/root/sim_bots/poly_dashboard/.bridge_secret")
COLLECTOR_PATH = os.getenv("HUB_COLLECTOR_PATH", "/root/sim_bots/hub_collector.py")

ALLOWED_BOTS = frozenset(
    {
        "poly_copy",
        "poly_weather",
        "poly_crypto",
        "poly_sport",
        "live_poly_copy",
        "live_poly_weather",
    }
)
TG_ALLOWED_ACTIONS = frozenset({"pause", "resume"})
DASHBOARD_ALLOWED_ACTIONS = frozenset({"pause", "resume", "toggle_whale", "docker_status"})
ALL_ALLOWED_ACTIONS = TG_ALLOWED_ACTIONS | DASHBOARD_ALLOWED_ACTIONS

WHALE_TOGGLE_TARGETS: dict[str, tuple[str, str]] = {
    "poly_copy": (
        "/root/sim_bots/poly_copy/config.json",
        "/root/sim_bots/poly_copy/data/sim_bots.db",
    ),
    "live_poly_copy": (
        "/root/live_bots/poly_copy/config.json",
        "/root/live_bots/poly_copy/data/live_copy.db",
    ),
}
SAFE_WHALE_ADDR_RE = re.compile(r"^0x[a-f0-9]{40}$")

ALLOWED_DOCKER_CONTAINERS = frozenset(
    {
        "sim_poly_copy",
        "sim_poly_weather",
        "sim_poly_crypto",
        "sim_poly_sport",
        "sim_poly_news",
        "poly_tg_hub",
        "live_poly_copy",
        "live_poly_weather",
        "live_poly_tg_hub",
        "poly_dashboard",
    }
)
DOCKER_CONTAINER_PRIORITY = {
    "live_poly_copy": 0,
    "live_poly_weather": 1,
    "live_poly_tg_hub": 2,
    "sim_poly_copy": 3,
    "sim_poly_weather": 4,
    "sim_poly_crypto": 5,
    "sim_poly_sport": 6,
    "poly_tg_hub": 7,
    "sim_poly_news": 8,
    "poly_dashboard": 9,
}


def _read_secret_file(path_str: str) -> str:
    p = Path(path_str)
    if not p.is_file():
        return ""
    sec = p.read_text(encoding="utf-8").strip()
    if len(sec) < 16:
        raise RuntimeError(f"Bridge secret too short: {p}")
    return sec


def load_client_secrets() -> dict[str, tuple[str, frozenset[str]]]:
    """Load per-client (secret, allowed_actions) map for strict client isolation (P2-8)."""
    clients: dict[str, tuple[str, frozenset[str]]] = {}

    env_tg = os.getenv("CONTROL_BRIDGE_SECRET", "").strip()
    if env_tg:
        if len(env_tg) < 16:
            raise RuntimeError("CONTROL_BRIDGE_SECRET too short")
        clients["tg_hub"] = (env_tg, TG_ALLOWED_ACTIONS)
    else:
        tg_sec = _read_secret_file(SECRET_FILE)
        if tg_sec:
            clients["tg_hub"] = (tg_sec, TG_ALLOWED_ACTIONS)

    env_live_tg = os.getenv("CONTROL_LIVE_TG_SECRET", "").strip()
    if env_live_tg:
        if len(env_live_tg) < 16:
            raise RuntimeError("CONTROL_LIVE_TG_SECRET too short")
        clients["live_tg_hub"] = (env_live_tg, TG_ALLOWED_ACTIONS)
    else:
        live_tg_sec = _read_secret_file(LIVE_TG_SECRET_FILE)
        if live_tg_sec:
            clients["live_tg_hub"] = (live_tg_sec, TG_ALLOWED_ACTIONS)

    env_dash = os.getenv("CONTROL_DASHBOARD_SECRET", "").strip()
    if env_dash:
        if len(env_dash) < 16:
            raise RuntimeError("CONTROL_DASHBOARD_SECRET too short")
        clients["dashboard"] = (env_dash, DASHBOARD_ALLOWED_ACTIONS)
    else:
        dash_sec = _read_secret_file(DASHBOARD_SECRET_FILE)
        if dash_sec:
            clients["dashboard"] = (dash_sec, DASHBOARD_ALLOWED_ACTIONS)

    if not clients:
        raise RuntimeError(
            f"No bridge secrets found (checked {SECRET_FILE}, {LIVE_TG_SECRET_FILE}, {DASHBOARD_SECRET_FILE})"
        )
    return clients


def load_secret() -> str:
    """Backwards-compatible helper returning the primary tg_hub secret."""
    clients = load_client_secrets()
    if "tg_hub" in clients:
        return clients["tg_hub"][0]
    return next(iter(clients.values()))[0]


def _authenticate(
    token: str,
    clients: dict[str, tuple[str, frozenset[str]]],
) -> tuple[str, frozenset[str]] | None:
    if not token:
        return None
    matched: tuple[str, frozenset[str]] | None = None
    for client_name, (expected_secret, actions) in clients.items():
        if hmac.compare_digest(token, expected_secret):
            matched = (client_name, actions)
    return matched


def _parse_mem_to_mb(mem_str: str) -> float:
    s = mem_str.strip()
    for suffix, factor in (
        ("GiB", 1024.0),
        ("MiB", 1.0),
        ("KiB", 1.0 / 1024.0),
        ("GB", 1000.0),
        ("MB", 1.0),
        ("kB", 1.0 / 1000.0),
        ("B", 1.0 / (1024.0 * 1024.0)),
    ):
        if s.endswith(suffix):
            try:
                return round(float(s[: -len(suffix)].strip()) * factor, 2)
            except ValueError:
                return 0.0
    return 0.0


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def collect_allowlisted_docker_status() -> dict[str, Any]:
    """Read-only Docker container status filtered strictly to PolyHub containers."""
    ps_map: dict[str, dict[str, Any]] = {}
    try:
        out = subprocess.check_output(
            ["docker", "ps", "-a", "--format", "{{.Names}}|{{.Image}}|{{.Status}}|{{.RunningFor}}"],
            stderr=subprocess.DEVNULL,
            timeout=6,
            text=True,
        )
        for line in out.strip().splitlines():
            parts = line.split("|")
            if len(parts) < 4:
                continue
            name = parts[0].strip()
            if name not in ALLOWED_DOCKER_CONTAINERS:
                continue
            status = parts[2].strip()
            ps_map[name] = {
                "name": name,
                "image": parts[1].strip(),
                "status": status,
                "running": status.lower().startswith("up"),
                "running_for": parts[3].strip(),
                "cpu_pct": 0.0,
                "mem_usage": "-",
                "mem_used_mb": 0.0,
                "mem_pct": 0.0,
                "net_io": "-",
            }
    except Exception as exc:
        logger.warning("docker_status ps failed: %s", exc)
        return {"ok": False, "error": "docker_ps_failed", "containers": []}

    running_names = [name for name, item in ps_map.items() if item.get("running")]
    if running_names:
        try:
            stats_out = subprocess.check_output(
                [
                    "docker",
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}",
                    *running_names,
                ],
                stderr=subprocess.DEVNULL,
                timeout=8,
                text=True,
            )
            for line in stats_out.strip().splitlines():
                parts = line.split("|")
                if len(parts) < 5:
                    continue
                name = parts[0].strip()
                if name not in ps_map:
                    continue
                cpu_str = parts[1].strip().rstrip("%")
                mem_usage = parts[2].strip()
                mem_used_part = mem_usage.split("/")[0].strip() if "/" in mem_usage else mem_usage
                mem_pct_str = parts[3].strip().rstrip("%")
                ps_map[name].update(
                    {
                        "cpu_pct": round(_safe_float(cpu_str), 2),
                        "mem_usage": mem_usage,
                        "mem_used_mb": _parse_mem_to_mb(mem_used_part),
                        "mem_pct": round(_safe_float(mem_pct_str), 2),
                        "net_io": parts[4].strip(),
                    }
                )
        except Exception as exc:
            logger.debug("docker_status stats skipped: %s", exc)

    containers = list(ps_map.values())
    containers.sort(
        key=lambda c: (
            DOCKER_CONTAINER_PRIORITY.get(c["name"], 99),
            -_safe_float(c.get("mem_used_mb"), 0.0),
            c["name"],
        )
    )
    return {"ok": True, "containers": containers}


def execute_toggle_whale(
    bot_id: str,
    address: str,
    is_active: bool,
    *,
    targets: dict[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Toggle tracked whale is_active in config.json (inode-preserving) + SQLite tracked_wallets."""
    target_map = targets or WHALE_TOGGLE_TARGETS
    if bot_id not in target_map:
        return {"ok": False, "error": f"whales_not_supported:{bot_id}"}
    addr = str(address or "").strip().lower()
    if not SAFE_WHALE_ADDR_RE.match(addr):
        return {"ok": False, "error": f"invalid_whale_address:{addr}"}

    cfg_path_str, db_path_str = target_map[bot_id]
    cfg_path = Path(cfg_path_str)
    db_path = Path(db_path_str)
    if not cfg_path.is_file():
        return {"ok": False, "error": f"config_not_found:{cfg_path}"}

    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    wallets = data.get("tracked_wallets")
    if not isinstance(wallets, list):
        return {"ok": False, "error": "tracked_wallets_missing"}

    target_entry = None
    prev_active = None
    label = addr[:10]
    for item in wallets:
        if isinstance(item, dict) and str(item.get("address") or "").strip().lower() == addr:
            target_entry = item
            prev_active = bool(item.get("is_active", True))
            label = str(item.get("label") or label)
            item["is_active"] = bool(is_active)
            break

    if target_entry is None:
        return {"ok": False, "error": f"whale_not_found:{addr}"}

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bak_path = cfg_path.with_name(f"{cfg_path.name}.bak.{ts}")
    shutil.copy2(cfg_path, bak_path)

    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp_path = cfg_path.with_name(f"{cfg_path.name}.tmp.{ts}")
    tmp_path.write_text(serialized, encoding="utf-8")
    json.loads(tmp_path.read_text(encoding="utf-8"))
    # Preserve bind-mount inode so running containers see the updated config immediately
    with cfg_path.open("w", encoding="utf-8") as fh:
        fh.write(serialized)
        fh.flush()
        os.fsync(fh.fileno())
    tmp_path.unlink(missing_ok=True)

    db_updated = False
    if db_path.is_file():
        now_ts = int(time.time())
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            conn.execute("PRAGMA busy_timeout = 10000;")
            conn.execute("BEGIN IMMEDIATE;")
            if is_active:
                cur = conn.execute(
                    "UPDATE tracked_wallets SET is_active = 1, last_processed_ts = MAX(last_processed_ts, ?) WHERE LOWER(address) = ?",
                    (now_ts, addr),
                )
                if cur.rowcount == 0:
                    conn.execute(
                        "INSERT INTO tracked_wallets (address, label, is_active, last_processed_ts) VALUES (?, ?, 1, ?)",
                        (addr, label, now_ts),
                    )
            else:
                conn.execute(
                    "UPDATE tracked_wallets SET is_active = 0 WHERE LOWER(address) = ?",
                    (addr,),
                )
            conn.commit()
            db_updated = True
        finally:
            conn.close()

    return {
        "ok": True,
        "bot_id": bot_id,
        "address": addr,
        "label": label,
        "prev_is_active": prev_active,
        "is_active": bool(is_active),
        "db_updated": db_updated,
        "backup_path": str(bak_path),
    }


def handle_payload(
    raw: bytes,
    secret: str | dict[str, tuple[str, frozenset[str]]],
    *,
    whale_targets: dict[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    try:
        req = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"ok": False, "error": "invalid_json"}
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid_payload"}

    if isinstance(secret, str):
        clients: dict[str, tuple[str, frozenset[str]]] = {"default": (secret, ALL_ALLOWED_ACTIONS)}
    else:
        clients = secret

    tok = str(req.get("token") or "")
    auth_res = _authenticate(tok, clients)
    if auth_res is None:
        return {"ok": False, "error": "unauthorized"}
    client_name, allowed_actions = auth_res

    action = str(req.get("action") or "").strip().lower()
    if action not in ALL_ALLOWED_ACTIONS:
        return {"ok": False, "error": f"action_not_allowed:{action}"}
    if action not in allowed_actions:
        return {"ok": False, "error": f"action_forbidden_for_client:{client_name}:{action}"}

    if action == "docker_status":
        res = collect_allowlisted_docker_status()
        logger.info("Executed docker_status: client=%s ok=%s count=%d", client_name, res.get("ok"), len(res.get("containers") or []))
        return res

    bot_id = str(req.get("bot_id") or "").strip()
    if bot_id not in ALLOWED_BOTS:
        return {"ok": False, "error": f"bot_not_allowed:{bot_id}"}

    if action == "toggle_whale":
        addr = str(req.get("address") or "").strip().lower()
        is_active = req.get("is_active")
        if not isinstance(is_active, bool):
            return {"ok": False, "error": "invalid_is_active_bool"}
        try:
            res = execute_toggle_whale(bot_id, addr, is_active, targets=whale_targets)
            logger.info(
                "Executed toggle_whale: client=%s bot=%s addr=%s is_active=%s ok=%s",
                client_name,
                bot_id,
                addr[:10],
                is_active,
                res.get("ok"),
            )
            return res
        except Exception as exc:
            logger.error("toggle_whale failed (%s/%s): %s", bot_id, addr[:10], exc)
            return {"ok": False, "error": str(exc)}

    try:
        out = subprocess.check_output(
            ["python3", COLLECTOR_PATH, "--action", action, "--bot", bot_id],
            stderr=subprocess.PIPE,
            timeout=10,
            text=True,
        )
        res = json.loads(out.strip())
        logger.info(
            "Executed toggle: client=%s bot=%s action=%s ok=%s",
            client_name,
            bot_id,
            action,
            res.get("ok"),
        )
        return res
    except subprocess.CalledProcessError as exc:
        logger.error("hub_collector failed (%s/%s): %s", bot_id, action, exc.stderr)
        return {"ok": False, "error": f"collector_failed:{exc.returncode}"}
    except Exception as exc:
        logger.error("Unexpected error (%s/%s): %s", bot_id, action, exc)
        return {"ok": False, "error": str(exc)}


def main() -> int:
    clients = load_client_secrets()
    sock_path = Path(SOCKET_PATH)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_path.parent, 0o750)
    if sock_path.exists():
        sock_path.unlink()

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    os.chmod(sock_path, 0o660)  # Strict owner/group permissions (P2-8); containers run root:root + per-client HMAC secrets
    srv.listen(16)
    srv.settimeout(1.0)
    logger.info(
        "Listening on Unix socket %s (mode=0660, clients=%s)",
        sock_path,
        ",".join(sorted(clients.keys())),
    )

    running = True

    def _stop(*_args):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        while running:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            with conn:
                conn.settimeout(5.0)
                chunks: list[bytes] = []
                total = 0
                while total < 16384:
                    data = conn.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                    total += len(data)
                    if b"\n" in data:
                        break
                resp = handle_payload(b"".join(chunks), clients)
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        srv.close()
        if sock_path.exists():
            sock_path.unlink()
        logger.info("Control bridge stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
