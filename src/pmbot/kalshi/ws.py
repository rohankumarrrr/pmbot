"""Async Kalshi SBE WebSocket client with auto-reconnect and sequence-gap recovery."""

from __future__ import annotations

import asyncio
import inspect
import json
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from ..orderbook import BookManager
from .client import KalshiClient
from .sbe import OrderbookDelta, OrderbookSnapshot, SBEEvent, SUBPROTOCOL, decode_sbe

WS_URLS: dict[tuple[str, str], str] = {
    ("prod", "external-api-ws"): "wss://external-api-ws.kalshi.com/trade-api/ws/v2",
    ("demo", "external-api-ws"): "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2",
    ("prod", "user-ws"): "wss://user-ws.kalshi.com/trade-api/ws/v2",
    ("demo", "user-ws"): "wss://user-ws.demo.kalshi.co/trade-api/ws/v2",
    ("prod", "external-feeds"): "wss://external-feeds.kalshi.com/trade-api/v2/external-feeds",
    ("demo", "external-feeds"): "wss://external-feeds.demo.kalshi.co/trade-api/v2/external-feeds",
}

TERMINAL_RESUBSCRIBE_CODES = frozenset({10, 25})

_UPDATE_ACTIONS: dict[str, str] = {
    "add_markets": "add_markets",
    "remove_markets": "delete_markets",
    "delete_markets": "delete_markets",
    "get_snapshot": "get_snapshot",
    "subscribe_indices": "subscribe_indices",
    "unsubscribe_indices": "unsubscribe_indices",
    "indexlist": "indexlist",
}


class SubprotocolError(RuntimeError):
    """Raised when the server does not negotiate `kalshi.predictions.sbe.v1`."""


@dataclass(slots=True)
class ControlMessage:
    type: str
    id: int | None
    sid: int | None
    msg: dict[str, Any]
    raw: dict[str, Any]


@dataclass(slots=True)
class SubscriptionSpec:
    channels: list[str]
    market_tickers: list[str] | None = None
    index_ids: list[str] | None = None
    send_initial_snapshot: bool | None = None
    extra_params: dict[str, Any] = field(default_factory=dict)


StreamEvent = SBEEvent | ControlMessage
EventCallback = Callable[[StreamEvent], Awaitable[None] | None]


def resolve_ws_url(endpoint: str = "external-api-ws", env: str = "prod") -> str:
    key = (env, endpoint)
    if key not in WS_URLS:
        raise ValueError(f"unknown Kalshi WS target env={env!r} endpoint={endpoint!r}")
    return WS_URLS[key]


def _infer_env(client: KalshiClient) -> str:
    return "demo" if "demo" in client.base_url else "prod"


def _parse_control(raw_text: str) -> ControlMessage:
    data = json.loads(raw_text)
    msg = data.get("msg") if isinstance(data.get("msg"), dict) else {}
    sid = data.get("sid") if data.get("sid") is not None else msg.get("sid")
    return ControlMessage(
        type=str(data.get("type", "")),
        id=data.get("id"),
        sid=int(sid) if sid is not None else None,
        msg=msg,
        raw=data,
    )


class KalshiSBEStream:
    def __init__(
        self,
        client: KalshiClient,
        *,
        endpoint: str = "external-api-ws",
        env: str | None = None,
        url: str | None = None,
        book_manager: BookManager | None = None,
        auto_reconnect: bool = True,
        backoff_base: float = 0.5,
        backoff_max: float = 30.0,
        ping_interval: float | None = 20.0,
        ping_timeout: float | None = 20.0,
        idle_timeout_s: float | None = None,
        max_size: int | None = 16 * 1024 * 1024,
        gap_resync_cooldown_s: float = 2.0,
        connect_fn: Callable[..., Any] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.client = client
        self.url = url or resolve_ws_url(endpoint, env or _infer_env(client))
        self.book_manager = book_manager
        self.auto_reconnect = auto_reconnect
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.idle_timeout_s = idle_timeout_s
        self.max_size = max_size
        self.gap_resync_cooldown_s = gap_resync_cooldown_s
        self._connect_fn = connect_fn or ws_connect
        self._rng = rng or random.Random()
        self.idle_reconnects = 0
        self.unsolicited_resubscribes = 0

        self._ws: Any = None
        self._req_id = 0
        self._closed = False
        self._pending_subscribes: dict[tuple[int, str], SubscriptionSpec] = {}
        self._active_subs: dict[int, SubscriptionSpec] = {}
        self._resubscribed_sids: set[int] = set()
        self._client_unsubscribed_sids: set[int] = set()
        self._last_gap_resync: dict[int, float] = {}
        self._reconnect_attempts = 0

    @property
    def connected(self) -> bool:
        return self._ws is not None

    @property
    def active_subscriptions(self) -> dict[int, SubscriptionSpec]:
        return dict(self._active_subs)

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _handshake_headers(self) -> dict[str, str]:
        if not self.client.authenticated:
            return {}
        path = urlsplit(self.url).path
        return self.client._auth_headers("GET", path)

    def _backoff_delay(self, attempt: int) -> float:
        base = min(self.backoff_max, self.backoff_base * (2**attempt))
        return base * self._rng.uniform(0.5, 1.5)

    async def connect(self) -> None:
        self._closed = False
        if self.book_manager is not None:
            for sid in list(self._active_subs):
                self.book_manager.reset_sid(sid)
        self._active_subs.clear()
        self._pending_subscribes.clear()
        self._last_gap_resync.clear()
        self._resubscribed_sids.clear()
        self._client_unsubscribed_sids.clear()
        ws = await self._connect_fn(
            self.url,
            additional_headers=self._handshake_headers(),
            subprotocols=[SUBPROTOCOL],
            ping_interval=self.ping_interval,
            ping_timeout=self.ping_timeout,
            max_size=self.max_size,
        )
        if ws.subprotocol != SUBPROTOCOL:
            await ws.close()
            raise SubprotocolError(
                f"expected subprotocol {SUBPROTOCOL!r}, server negotiated {ws.subprotocol!r}"
            )
        self._ws = ws
        self._reconnect_attempts = 0

    async def close(self) -> None:
        self._closed = True
        ws = self._ws
        self._ws = None
        if ws is not None:
            await ws.close()

    async def __aenter__(self) -> KalshiSBEStream:
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def _send_json(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("WebSocket is not connected")
        await self._ws.send(json.dumps(payload))

    async def subscribe(
        self,
        channels: Iterable[str],
        *,
        market_tickers: Iterable[str] | None = None,
        index_ids: Iterable[str] | None = None,
        send_initial_snapshot: bool | None = None,
        **extra_params: Any,
    ) -> int:
        channel_list = list(channels)
        tickers = list(market_tickers) if market_tickers is not None else None
        indices = list(index_ids) if index_ids is not None else None
        req_id = self._next_id()
        params: dict[str, Any] = {"channels": channel_list, **extra_params}
        if tickers is not None:
            params["market_tickers"] = tickers
        if indices is not None:
            params["index_ids"] = indices
        if send_initial_snapshot is not None:
            params["send_initial_snapshot"] = send_initial_snapshot
        for ch in channel_list:
            self._pending_subscribes[(req_id, ch)] = SubscriptionSpec(
                channels=[ch],
                market_tickers=list(tickers) if tickers is not None else None,
                index_ids=list(indices) if indices is not None else None,
                send_initial_snapshot=send_initial_snapshot,
                extra_params=dict(extra_params),
            )
        await self._send_json({"id": req_id, "cmd": "subscribe", "params": params})
        return req_id

    async def unsubscribe(self, sids: int | Iterable[int]) -> int:
        sid_list = [sids] if isinstance(sids, int) else list(sids)
        req_id = self._next_id()
        for sid in sid_list:
            self._client_unsubscribed_sids.add(sid)
            self._active_subs.pop(sid, None)
            self._last_gap_resync.pop(sid, None)
            if self.book_manager is not None:
                self.book_manager.clear_sid(sid)
        await self._send_json({"id": req_id, "cmd": "unsubscribe", "params": {"sids": sid_list}})
        return req_id

    async def update_subscription(
        self,
        sids: int | Iterable[int],
        action: str,
        *,
        market_tickers: Iterable[str] | None = None,
        index_ids: Iterable[str] | None = None,
        send_initial_snapshot: bool | None = None,
        **extra_params: Any,
    ) -> int:
        wire_action = _UPDATE_ACTIONS.get(action)
        if wire_action is None:
            raise ValueError(f"unsupported update_subscription action {action!r}")
        sid_list = [sids] if isinstance(sids, int) else list(sids)
        tickers = list(market_tickers) if market_tickers is not None else None
        indices = list(index_ids) if index_ids is not None else None
        req_id = self._next_id()
        params: dict[str, Any] = {"sids": sid_list, "action": wire_action, **extra_params}
        if tickers is not None:
            params["market_tickers"] = tickers
        if indices is not None:
            params["index_ids"] = indices
        if send_initial_snapshot is not None:
            params["send_initial_snapshot"] = send_initial_snapshot
        await self._send_json({"id": req_id, "cmd": "update_subscription", "params": params})
        self._apply_local_spec_update(sid_list, wire_action, tickers, indices)
        return req_id

    def _apply_local_spec_update(
        self,
        sid_list: list[int],
        wire_action: str,
        tickers: list[str] | None,
        indices: list[str] | None,
    ) -> None:
        for sid in sid_list:
            spec = self._active_subs.get(sid)
            if spec is None:
                continue
            if wire_action == "add_markets" and tickers:
                existing = list(spec.market_tickers or [])
                for t in tickers:
                    if t not in existing:
                        existing.append(t)
                spec.market_tickers = existing
            elif wire_action == "delete_markets" and tickers and spec.market_tickers is not None:
                remove_set = set(tickers)
                spec.market_tickers = [t for t in spec.market_tickers if t not in remove_set]
            elif wire_action == "subscribe_indices" and indices:
                existing = list(spec.index_ids or [])
                for idx in indices:
                    if idx not in existing:
                        existing.append(idx)
                spec.index_ids = existing
            elif wire_action == "unsubscribe_indices" and indices and spec.index_ids is not None:
                remove_set = set(indices)
                spec.index_ids = [idx for idx in spec.index_ids if idx not in remove_set]

    async def _handle_control(self, ctrl: ControlMessage) -> None:
        if ctrl.type == "subscribed" and ctrl.sid is not None:
            channel = str(ctrl.msg.get("channel", ""))
            spec = None
            if ctrl.id is not None:
                spec = self._pending_subscribes.pop((ctrl.id, channel), None)
            if spec is None and channel:
                spec = SubscriptionSpec(channels=[channel])
            if spec is not None:
                self._active_subs[ctrl.sid] = spec
            self._resubscribed_sids.discard(ctrl.sid)
            return

        if ctrl.type == "unsubscribed" and ctrl.sid is not None:
            if ctrl.sid in self._resubscribed_sids:
                self._resubscribed_sids.discard(ctrl.sid)
                return
            if ctrl.sid in self._client_unsubscribed_sids:
                self._client_unsubscribed_sids.discard(ctrl.sid)
                self._active_subs.pop(ctrl.sid, None)
                self._last_gap_resync.pop(ctrl.sid, None)
                if self.book_manager is not None:
                    self.book_manager.clear_sid(ctrl.sid)
                return
            # Unsolicited server-side eviction (e.g. backend recycle): restore the subscription
            if ctrl.sid in self._active_subs:
                self.unsolicited_resubscribes += 1
                await self._resubscribe_sid(ctrl.sid)
                return
            self._active_subs.pop(ctrl.sid, None)
            self._last_gap_resync.pop(ctrl.sid, None)
            if self.book_manager is not None:
                self.book_manager.clear_sid(ctrl.sid)
            return

        if ctrl.type == "error":
            code = ctrl.msg.get("code")
            if code in TERMINAL_RESUBSCRIBE_CODES and ctrl.sid is not None:
                await self._resubscribe_sid(ctrl.sid)

    async def _resubscribe_sid(self, sid: int) -> None:
        spec = self._active_subs.pop(sid, None)
        self._last_gap_resync.pop(sid, None)
        self._resubscribed_sids.add(sid)
        if self.book_manager is not None:
            self.book_manager.clear_sid(sid)
        if spec is None:
            return
        await self.subscribe(
            spec.channels,
            market_tickers=spec.market_tickers,
            index_ids=spec.index_ids,
            send_initial_snapshot=spec.send_initial_snapshot,
            **spec.extra_params,
        )

    async def _handle_gap(self, event: OrderbookSnapshot | OrderbookDelta) -> None:
        now = time.monotonic()
        last = self._last_gap_resync.get(event.sid, 0.0)
        if now - last < self.gap_resync_cooldown_s:
            return
        self._last_gap_resync[event.sid] = now
        spec = self._active_subs.get(event.sid)
        tickers: list[str]
        if spec is not None and spec.market_tickers:
            tickers = list(spec.market_tickers)
        elif self.book_manager is not None:
            known = self.book_manager.sid_tickers(event.sid)
            tickers = sorted(known | {event.market_ticker})
        else:
            tickers = [event.market_ticker]
        await self.update_subscription(event.sid, "get_snapshot", market_tickers=tickers)

    async def _handle_sbe(self, event: SBEEvent) -> None:
        if self.book_manager is None:
            return
        if isinstance(event, (OrderbookSnapshot, OrderbookDelta)):
            if isinstance(event, OrderbookSnapshot):
                self._last_gap_resync.pop(event.sid, None)
            gap_detected = self.book_manager.apply(event)
            if gap_detected:
                await self._handle_gap(event)

    async def _reconnect(self) -> None:
        saved = list(self._active_subs.values()) + list(self._pending_subscribes.values())
        if self.book_manager is not None:
            for sid in list(self._active_subs):
                self.book_manager.reset_sid(sid)
        self._active_subs.clear()
        self._pending_subscribes.clear()
        self._last_gap_resync.clear()
        self._resubscribed_sids.clear()
        self._client_unsubscribed_sids.clear()
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        # Never spin in a silent reconnect loop with zero subscriptions: exit the
        # iterator so the caller's outer loop cleanly re-subscribes base channels.
        if not saved:
            return
        attempt = 0
        while not self._closed:
            delay = self._backoff_delay(attempt)
            attempt += 1
            self._reconnect_attempts = attempt
            await asyncio.sleep(delay)
            if self._closed:
                return
            try:
                await self.connect()
                for spec in saved:
                    await self.subscribe(
                        spec.channels,
                        market_tickers=spec.market_tickers,
                        index_ids=spec.index_ids,
                        send_initial_snapshot=spec.send_initial_snapshot,
                        **spec.extra_params,
                    )
            except SubprotocolError:
                raise
            except Exception:
                self._pending_subscribes.clear()
                ws = self._ws
                self._ws = None
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                continue
            self._reconnect_attempts = 0
            return

    def __aiter__(self) -> AsyncIterator[StreamEvent]:
        return self._iter_events()

    async def _iter_events(self) -> AsyncIterator[StreamEvent]:
        if self._ws is None and not self._closed:
            await self.connect()
        while not self._closed:
            ws = self._ws
            if ws is None:
                return
            try:
                if self.idle_timeout_s is not None and self.idle_timeout_s > 0.0:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self.idle_timeout_s)
                else:
                    raw = await ws.recv()
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    event: StreamEvent = decode_sbe(raw)
                    await self._handle_sbe(event)
                else:
                    event = _parse_control(raw)
                    await self._handle_control(event)
            except asyncio.TimeoutError:
                if self._closed or not self.auto_reconnect:
                    self._ws = None
                    return
                self.idle_reconnects += 1
                await self._reconnect()
                continue
            except (ConnectionClosed, OSError):
                if self._closed or not self.auto_reconnect:
                    self._ws = None
                    return
                await self._reconnect()
                continue
            yield event

    async def run(self, on_event: EventCallback) -> None:
        async for event in self:
            result = on_event(event)
            if inspect.isawaitable(result):
                await result
