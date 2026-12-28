"""Real-time Polymarket CLOB WebSocket (`market` channel) client with auto-reconnect & L2 book state."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable

try:
    import websockets
except ImportError:  # pragma: no cover - installed in Docker container; optional for offline unit tests
    websockets = None  # type: ignore[assignment]

logger = logging.getLogger("poly_maker.ws")

CLOB_WS_MARKET_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


@dataclass(slots=True)
class LiveBookTop:
    token_id: str
    best_bid: float
    best_ask: float
    midpoint: float
    spread: float
    ts_utc: datetime
    source: str = "ws"


class ClobMarketWebSocket:
    """Async CLOB WebSocket subscriber for YES tokens of active maker markets.

    - Subscribes via `{"assets_ids": [...], "type": "market"}`.
    - Sends `"PING"` every 15s and auto-reconnects with bounded exponential backoff.
    - Tracks local L2 top-of-book state (`best_bid`, `best_ask`, `midpoint`) and invokes
      `on_top_update(LiveBookTop)` on every valid update.
    """

    def __init__(
        self,
        *,
        on_top_update: Callable[[LiveBookTop], Awaitable[None]],
        ws_url: str = CLOB_WS_MARKET_URL,
        ping_interval_sec: float = 15.0,
    ) -> None:
        self._on_top_update = on_top_update
        self.ws_url = ws_url
        self.ping_interval_sec = float(ping_interval_sec)

        self._asset_ids: list[str] = []
        self._books: dict[str, tuple[dict[float, float], dict[float, float]]] = {}
        self._tops: dict[str, LiveBookTop] = {}
        self._ws: Any = None
        self._stop = asyncio.Event()
        self._resubscribe = asyncio.Event()

        self.connected: bool = False
        self.messages_total: int = 0
        self.reconnects: int = 0
        self.last_message_monotonic: float = 0.0
        self.last_message_iso: str = ""

    @property
    def is_healthy(self) -> bool:
        if not self.connected:
            return False
        if self.last_message_monotonic <= 0.0:
            return True
        return (time.monotonic() - self.last_message_monotonic) < 45.0

    def get_top(self, token_id: str) -> LiveBookTop | None:
        return self._tops.get(token_id)

    def seed_top_from_rest(self, token_id: str, best_bid: float, best_ask: float, *, now_utc: datetime | None = None) -> None:
        if best_bid <= 0.0 or best_ask <= 0.0 or best_bid >= best_ask:
            return
        now = now_utc or datetime.now(timezone.utc)
        self._tops[token_id] = LiveBookTop(
            token_id=token_id,
            best_bid=round(best_bid, 6),
            best_ask=round(best_ask, 6),
            midpoint=round((best_bid + best_ask) / 2.0, 6),
            spread=round(best_ask - best_bid, 6),
            ts_utc=now,
            source="rest",
        )

    async def set_asset_ids(self, asset_ids: Iterable[str]) -> None:
        cleaned = sorted({str(a).strip() for a in asset_ids if str(a).strip()})
        if cleaned == self._asset_ids:
            return
        self._asset_ids = cleaned
        # Prune stale books for removed assets
        keep = set(cleaned)
        for tid in list(self._books.keys()):
            if tid not in keep:
                self._books.pop(tid, None)
                self._tops.pop(tid, None)
        self._resubscribe.set()
        if self._ws is not None and cleaned:
            try:
                await self._ws.send(json.dumps({"assets_ids": cleaned, "type": "market"}))
                logger.info("WS resubscribed to %d market assets", len(cleaned))
            except Exception as exc:
                logger.debug("WS inline resubscribe failed (will reconnect): %s", exc)

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            if not self._asset_ids:
                try:
                    await asyncio.wait_for(self._resubscribe.wait(), timeout=2.0)
                    self._resubscribe.clear()
                except asyncio.TimeoutError:
                    continue
                if not self._asset_ids:
                    continue

            try:
                if websockets is None:
                    raise RuntimeError("websockets package is not installed")
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=None,  # Polymarket uses text "PING" / "PONG"
                    close_timeout=5.0,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    backoff = 1.0
                    sub_payload = json.dumps({"assets_ids": list(self._asset_ids), "type": "market"})
                    await ws.send(sub_payload)
                    logger.info("WS connected (%s), subscribed to %d assets", self.ws_url, len(self._asset_ids))

                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    try:
                        async for raw_msg in ws:
                            if self._stop.is_set():
                                break
                            self.messages_total += 1
                            self.last_message_monotonic = time.monotonic()
                            self.last_message_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                            if raw_msg in ("PONG", "PING", ""):
                                continue
                            await self._handle_raw_message(raw_msg)
                    finally:
                        ping_task.cancel()
                        try:
                            await ping_task
                        except asyncio.CancelledError:
                            pass
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.reconnects += 1
                logger.warning("WS disconnected (%s); reconnecting in %.1fs", exc, backoff)
            finally:
                self.connected = False
                self._ws = None

            if not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 2.0)

    async def _ping_loop(self, ws: Any) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(self.ping_interval_sec)
            try:
                await ws.send("PING")
            except Exception:
                return

    async def _handle_raw_message(self, raw_msg: str | bytes) -> None:
        if isinstance(raw_msg, bytes):
            raw_msg = raw_msg.decode("utf-8", errors="ignore")
        try:
            payload = json.loads(raw_msg)
        except json.JSONDecodeError:
            return

        events = payload if isinstance(payload, list) else [payload]
        now_utc = datetime.now(timezone.utc)
        for ev in events:
            if not isinstance(ev, dict):
                continue
            await self._process_event(ev, now_utc)

    async def _process_event(self, ev: dict[str, Any], now_utc: datetime) -> None:
        ev_type = str(ev.get("event_type") or "").strip().lower()

        if ev_type == "book":
            tid = str(ev.get("asset_id") or "").strip()
            if not tid or (self._asset_ids and tid not in self._asset_ids):
                return
            bids: dict[float, float] = {}
            asks: dict[float, float] = {}
            for lv in ev.get("bids") or []:
                if isinstance(lv, dict):
                    try:
                        p, s = float(lv["price"]), float(lv["size"])
                        if 0.0 < p < 1.0 and s > 0.0:
                            bids[round(p, 6)] = s
                    except (KeyError, TypeError, ValueError):
                        pass
            for lv in ev.get("asks") or []:
                if isinstance(lv, dict):
                    try:
                        p, s = float(lv["price"]), float(lv["size"])
                        if 0.0 < p < 1.0 and s > 0.0:
                            asks[round(p, 6)] = s
                    except (KeyError, TypeError, ValueError):
                        pass
            self._books[tid] = (bids, asks)
            await self._emit_from_book(tid, now_utc)
            return

        if ev_type == "best_bid_ask":
            tid = str(ev.get("asset_id") or "").strip()
            if not tid or (self._asset_ids and tid not in self._asset_ids):
                return
            try:
                bb = float(ev.get("best_bid") or 0.0)
                ba = float(ev.get("best_ask") or 0.0)
            except (TypeError, ValueError):
                return
            if 0.0 < bb < ba < 1.0:
                await self._emit_top(tid, bb, ba, now_utc)
            return

        if ev_type == "price_change":
            changes = ev.get("price_changes") or ev.get("changes") or []
            if isinstance(changes, list):
                touched: set[str] = set()
                for ch in changes:
                    if not isinstance(ch, dict):
                        continue
                    tid = str(ch.get("asset_id") or ev.get("asset_id") or "").strip()
                    if not tid or (self._asset_ids and tid not in self._asset_ids):
                        continue
                    # Newer Polymarket price_change messages include best_bid & best_ask directly
                    bb_raw = ch.get("best_bid")
                    ba_raw = ch.get("best_ask")
                    if bb_raw is not None and ba_raw is not None:
                        try:
                            bb, ba = float(bb_raw), float(ba_raw)
                            if 0.0 < bb < ba < 1.0:
                                await self._emit_top(tid, bb, ba, now_utc)
                                continue
                        except (TypeError, ValueError):
                            pass
                    # Otherwise mutate cached L2 side
                    try:
                        px = round(float(ch["price"]), 6)
                        sz = float(ch["size"])
                        side = str(ch.get("side") or "").upper()
                    except (KeyError, TypeError, ValueError):
                        continue
                    bids, asks = self._books.setdefault(tid, ({}, {}))
                    target = bids if side == "BUY" else asks if side == "SELL" else None
                    if target is not None and 0.0 < px < 1.0:
                        if sz <= 0.0:
                            target.pop(px, None)
                        else:
                            target[px] = sz
                        touched.add(tid)
                for tid in touched:
                    await self._emit_from_book(tid, now_utc)

    async def _emit_from_book(self, tid: str, now_utc: datetime) -> None:
        bids, asks = self._books.get(tid, ({}, {}))
        if not bids or not asks:
            return
        bb = max(bids.keys())
        ba = min(asks.keys())
        if 0.0 < bb < ba < 1.0:
            await self._emit_top(tid, bb, ba, now_utc)

    async def _emit_top(self, tid: str, best_bid: float, best_ask: float, now_utc: datetime) -> None:
        top = LiveBookTop(
            token_id=tid,
            best_bid=round(best_bid, 6),
            best_ask=round(best_ask, 6),
            midpoint=round((best_bid + best_ask) / 2.0, 6),
            spread=round(best_ask - best_bid, 6),
            ts_utc=now_utc,
            source="ws",
        )
        self._tops[tid] = top
        try:
            await self._on_top_update(top)
        except Exception as exc:
            logger.exception("Error in WS on_top_update callback for %s: %s", tid[:16], exc)
