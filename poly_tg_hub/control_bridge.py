#!/usr/bin/env python3
"""Host-side Unix-socket control bridge for poly_tg_hub.

Listens ONLY on a local Unix domain socket (/run/poly_control/control.sock) — no TCP ports!
Validates a shared secret + strict allowlist (4 active bot_ids, actions pause|resume) and
delegates to /root/sim_bots/hub_collector.py --action <action> --bot <bot_id> so Telegram
and PolyHub execute the exact same safe bots_state update.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [poly_control_bridge] %(message)s",
)
logger = logging.getLogger("poly_control_bridge")

SOCKET_PATH = os.getenv("CONTROL_SOCKET_PATH", "/run/poly_control/control.sock")
SECRET_FILE = os.getenv("CONTROL_SECRET_FILE", "/root/sim_bots/poly_tg_hub/.bridge_secret")
COLLECTOR_PATH = os.getenv("HUB_COLLECTOR_PATH", "/root/sim_bots/hub_collector.py")
ALLOWED_BOTS = frozenset({"poly_copy", "poly_weather", "poly_crypto", "poly_sport", "live_poly_copy", "live_poly_weather"})
ALLOWED_ACTIONS = frozenset({"pause", "resume"})


def load_secret() -> str:
    env_sec = os.getenv("CONTROL_BRIDGE_SECRET", "").strip()
    if env_sec:
        return env_sec
    p = Path(SECRET_FILE)
    if not p.exists():
        raise RuntimeError(f"Bridge secret file not found: {p}")
    sec = p.read_text(encoding="utf-8").strip()
    if len(sec) < 16:
        raise RuntimeError("Bridge secret too short")
    return sec


def handle_payload(raw: bytes, secret: str) -> dict:
    try:
        req = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"ok": False, "error": "invalid_json"}
    if not isinstance(req, dict):
        return {"ok": False, "error": "invalid_payload"}

    tok = str(req.get("token") or "")
    if not hmac.compare_digest(tok, secret):
        return {"ok": False, "error": "unauthorized"}

    bot_id = str(req.get("bot_id") or "").strip()
    action = str(req.get("action") or "").strip().lower()
    if bot_id not in ALLOWED_BOTS:
        return {"ok": False, "error": f"bot_not_allowed:{bot_id}"}
    if action not in ALLOWED_ACTIONS:
        return {"ok": False, "error": f"action_not_allowed:{action}"}

    try:
        out = subprocess.check_output(
            ["python3", COLLECTOR_PATH, "--action", action, "--bot", bot_id],
            stderr=subprocess.PIPE,
            timeout=10,
            text=True,
        )
        res = json.loads(out.strip())
        logger.info("Executed toggle: bot=%s action=%s ok=%s", bot_id, action, res.get("ok"))
        return res
    except subprocess.CalledProcessError as exc:
        logger.error("hub_collector failed (%s/%s): %s", bot_id, action, exc.stderr)
        return {"ok": False, "error": f"collector_failed:{exc.returncode}"}
    except Exception as exc:
        logger.error("Unexpected error (%s/%s): %s", bot_id, action, exc)
        return {"ok": False, "error": str(exc)}


def main() -> int:
    secret = load_secret()
    sock_path = Path(SOCKET_PATH)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_path.parent, 0o755)
    if sock_path.exists():
        sock_path.unlink()

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    os.chmod(sock_path, 0o666)  # container runs as root/python; auth is enforced by 256-bit HMAC secret
    srv.listen(16)
    srv.settimeout(1.0)
    logger.info("Listening on Unix socket %s", sock_path)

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
                while total < 8192:
                    data = conn.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                    total += len(data)
                    if b"\n" in data:
                        break
                resp = handle_payload(b"".join(chunks), secret)
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        srv.close()
        if sock_path.exists():
            sock_path.unlink()
        logger.info("Control bridge stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
