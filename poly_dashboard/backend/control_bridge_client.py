"""Unix-socket client for host-side PolyHub allowlist control bridge (/run/poly_control/control.sock).

Used by poly_dashboard in hardened local mode so the dashboard container never needs
/var/run/docker.sock or read-write mounts of /root/live_bots (P0-3 / P2-8).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from pathlib import Path
from typing import Any, Callable

DEFAULT_CONTROL_SOCKET_PATH = "/run/poly_control/control.sock"


class DashboardControlBridgeClient:
    """Strictly allowlisted Unix-socket client for pause/resume, whale toggle, and read-only container status."""

    def __init__(
        self,
        socket_path: str | None = None,
        secret: str | None = None,
        *,
        sender_override: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.socket_path = (
            socket_path
            if socket_path is not None
            else (os.getenv("CONTROL_SOCKET_PATH") or DEFAULT_CONTROL_SOCKET_PATH).strip()
        )
        self.secret = (
            secret
            if secret is not None
            else (os.getenv("CONTROL_BRIDGE_SECRET") or "").strip()
        )
        self._sender_override = sender_override

    @classmethod
    def from_env(cls) -> "DashboardControlBridgeClient":
        return cls()

    def is_configured(self) -> bool:
        if self._sender_override is not None:
            return True
        if not self.secret or len(self.secret) < 16:
            return False
        if not self.socket_path:
            return False
        return Path(self.socket_path).exists()

    def _send_sync(self, payload: dict[str, Any], timeout_sec: float = 12.0) -> dict[str, Any]:
        if self._sender_override is not None:
            return self._sender_override(payload)
        if not hasattr(socket, "AF_UNIX"):
            raise RuntimeError("unix_sockets_unsupported")
        body = dict(payload)
        body["token"] = self.secret
        encoded = (json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout_sec)
            sock.connect(self.socket_path)
            sock.sendall(encoded)
            chunks: list[bytes] = []
            total = 0
            while total < 262_144:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
                total += len(data)
                if b"\n" in data:
                    break
        raw = b"".join(chunks).decode("utf-8").strip()
        if not raw:
            return {"ok": False, "error": "empty_bridge_response"}
        return json.loads(raw)

    async def toggle_bot(self, bot_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume"):
            raise ValueError("Invalid action; expected pause or resume")
        res = await asyncio.to_thread(
            self._send_sync,
            {"action": action, "bot_id": bot_id},
            12.0,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            err = str(res.get("error") if isinstance(res, dict) else "bridge_toggle_failed")
            if err.startswith("bot_not_allowed:"):
                raise LookupError(err)
            raise RuntimeError(f"Control bridge {action} failed for '{bot_id}': {err}")
        return res

    async def toggle_whale(self, bot_id: str, address: str, is_active: bool) -> dict[str, Any]:
        res = await asyncio.to_thread(
            self._send_sync,
            {
                "action": "toggle_whale",
                "bot_id": bot_id,
                "address": address,
                "is_active": bool(is_active),
            },
            15.0,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            err = str(res.get("error") if isinstance(res, dict) else "bridge_whale_toggle_failed")
            if err.startswith("whale_not_found:") or err.startswith("bot_not_allowed:"):
                raise LookupError(err)
            if err.startswith("invalid_whale_address:") or err.startswith("whales_not_supported:"):
                raise ValueError(err)
            raise RuntimeError(err)
        return res

    def get_docker_status_sync(self) -> list[dict[str, Any]]:
        if not self.is_configured():
            return []
        try:
            res = self._send_sync({"action": "docker_status"}, timeout_sec=8.0)
            if isinstance(res, dict) and res.get("ok") and isinstance(res.get("containers"), list):
                return list(res["containers"])
        except Exception:
            return []
        return []
