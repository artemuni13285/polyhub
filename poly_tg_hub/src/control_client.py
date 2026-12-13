"""Client for the host-side Unix-socket state control bridge (pause / resume sync with PolyHub)."""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any, Callable


class ControlBridgeClient:
    def __init__(
        self,
        socket_path: str,
        secret: str,
        executor_override: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.secret = secret
        self._override = executor_override

    def _toggle_sync(self, bot_id: str, action: str) -> dict[str, Any]:
        if self._override is not None:
            return self._override(bot_id, action)
        payload = json.dumps(
            {"token": self.secret, "bot_id": bot_id, "action": action},
            ensure_ascii=False,
        ) + "\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(12.0)
            s.connect(self.socket_path)
            s.sendall(payload.encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                data = s.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
        raw = b"".join(chunks).decode("utf-8").strip()
        if not raw:
            return {"ok": False, "error": "empty_bridge_response"}
        return json.loads(raw)

    async def toggle_bot(self, bot_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume"):
            return {"ok": False, "error": f"invalid_action:{action}"}
        try:
            return await asyncio.to_thread(self._toggle_sync, bot_id, action)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
