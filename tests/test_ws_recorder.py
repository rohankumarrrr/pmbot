from __future__ import annotations

import asyncio
import json
import struct
from collections import deque
from uuid import UUID

import pytest
from websockets.exceptions import ConnectionClosedOK
from websockets.frames import Close

from pmbot.kalshi.client import DEMO, PROD, KalshiClient
from pmbot.kalshi.sbe import SUBPROTOCOL, CfBenchmarks5HzEvent, OrderbookDelta, OrderbookSnapshot, TradeEvent
from pmbot.kalshi.ws import ControlMessage, KalshiSBEStream, SubprotocolError, resolve_ws_url
from pmbot.orderbook import BookManager
from pmbot.recorder import SBERecorder, iter_tape

UUID_A = UUID("11223344-5566-7788-99aa-bbccddeeff00")


def _encode_snapshot(sid: int, seq: int, clock: int, ticker: str, yes: list[tuple[int, int]]) -> bytes:
    fixed = struct.pack("<QQqQQB16s", sid, seq, 1_700_000_000_000, 0, clock, 1, UUID_A.bytes)
    ygrp = struct.pack("<HI", 10, len(yes)) + b"".join(struct.pack("<Hq", p, q) for p, q in yes)
    ngrp = struct.pack("<HI", 10, 0)
    tbytes = ticker.encode()
    tail = ygrp + ngrp + struct.pack("<I", len(tbytes)) + tbytes
    return struct.pack("<4H", len(fixed), 1, 1, 1) + fixed + tail


def _encode_delta(sid: int, seq: int, clock: int, ticker: str, price_cc: int, delta_cc: int, side: int = 1) -> bytes:
    fixed = struct.pack("<QQqQQ16sHqBq", sid, seq, 1_700_000_000_010, 0, clock, UUID_A.bytes, price_cc, delta_cc, side, -(1 << 63))
    tbytes = ticker.encode()
    return struct.pack("<4H", len(fixed), 2, 1, 1) + fixed + struct.pack("<I", len(tbytes)) + tbytes


class FakeWS:
    def __init__(self, frames: list[bytes | str | Exception], subprotocol: str | None = SUBPROTOCOL) -> None:
        self._frames: deque[bytes | str | Exception] = deque(frames)
        self.subprotocol = subprotocol
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> bytes | str:
        if not self._frames:
            raise ConnectionClosedOK(Close(1000, "done"), None)
        item = self._frames.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def test_resolve_ws_urls():
    assert resolve_ws_url("external-api-ws", "prod") == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
    assert resolve_ws_url("external-api-ws", "demo") == "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
    assert resolve_ws_url("user-ws", "prod") == "wss://user-ws.kalshi.com/trade-api/ws/v2"
    assert resolve_ws_url("user-ws", "demo") == "wss://user-ws.demo.kalshi.co/trade-api/ws/v2"
    assert resolve_ws_url("external-feeds", "prod") == "wss://external-feeds.kalshi.com/trade-api/v2/external-feeds"
    assert resolve_ws_url("external-feeds", "demo") == "wss://external-feeds.demo.kalshi.co/trade-api/v2/external-feeds"
    assert KalshiSBEStream(KalshiClient(DEMO), endpoint="user-ws").url.endswith("user-ws.demo.kalshi.co/trade-api/ws/v2")
    assert KalshiSBEStream(KalshiClient(PROD), endpoint="external-feeds").url.endswith("external-feeds.kalshi.com/trade-api/v2/external-feeds")
    with pytest.raises(ValueError):
        resolve_ws_url("unknown", "prod")


def test_ws_rejects_wrong_subprotocol():
    async def fake_connect(*args, **kwargs):
        assert kwargs["subprotocols"] == [SUBPROTOCOL]
        return FakeWS([], subprotocol=None)

    stream = KalshiSBEStream(KalshiClient(DEMO), connect_fn=fake_connect, auto_reconnect=False)
    with pytest.raises(SubprotocolError):
        asyncio.run(stream.connect())


def test_ws_gap_resync_and_update_subscription_and_terminal_error_resubscribe():
    frames = [
        json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 7}}),
        _encode_snapshot(7, 1, 10, "MKT-A", [(5000, 1000)]),
        _encode_delta(7, 4, 12, "MKT-A", 5000, 500),
        json.dumps({"type": "error", "sid": 7, "msg": {"code": 25, "msg": "buffer overflow", "sid": 7}}),
        json.dumps({"type": "unsubscribed", "sid": 7}),
        json.dumps({"id": 3, "type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 8}}),
        _encode_snapshot(8, 1, 20, "MKT-A", [(5100, 2000)]),
    ]
    fake = FakeWS(frames)

    async def fake_connect(*args, **kwargs):
        return fake

    async def scenario():
        mgr = BookManager()
        stream = KalshiSBEStream(
            KalshiClient(DEMO),
            book_manager=mgr,
            auto_reconnect=False,
            connect_fn=fake_connect,
        )
        seen = []
        async with stream:
            await stream.subscribe(["orderbook_delta"], market_tickers=["MKT-A"])
            async for ev in stream:
                seen.append(ev)
                if isinstance(ev, OrderbookSnapshot) and ev.sid == 8:
                    await stream.update_subscription(8, "add_markets", market_tickers=["MKT-B"])
                    await stream.update_subscription(8, "remove_markets", market_tickers=["MKT-A"])
                    await stream.update_subscription(8, "subscribe_indices", index_ids=["BRTI"])
        return seen, mgr, stream

    seen, mgr, stream = asyncio.run(scenario())
    assert isinstance(seen[0], ControlMessage) and seen[0].type == "subscribed"
    assert isinstance(seen[1], OrderbookSnapshot)
    assert isinstance(seen[2], OrderbookDelta)
    assert mgr.book("MKT-A").best_yes_bid() == 0.51

    cmds = [(m["cmd"], m["params"].get("action"), m["params"].get("sids")) for m in fake.sent]
    assert cmds[0] == ("subscribe", None, None)
    assert cmds[1] == ("update_subscription", "get_snapshot", [7])
    assert cmds[2] == ("subscribe", None, None)
    assert cmds[3] == ("update_subscription", "add_markets", [8])
    assert cmds[4] == ("update_subscription", "delete_markets", [8])
    assert cmds[5] == ("update_subscription", "subscribe_indices", [8])
    assert stream.active_subscriptions[8].market_tickers == ["MKT-B"]
    assert stream.active_subscriptions[8].index_ids == ["BRTI"]


def test_ws_reconnects_and_resubscribes_active_channels():
    ws1 = FakeWS(
        [
            json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "trade", "sid": 1}}),
            ConnectionClosedOK(Close(1006, "drop"), None),
        ]
    )
    ws2 = FakeWS(
        [
            json.dumps({"id": 2, "type": "subscribed", "msg": {"channel": "trade", "sid": 2}}),
        ]
    )
    sockets = deque([ws1, ws2])

    async def fake_connect(*args, **kwargs):
        return sockets.popleft()

    async def scenario():
        stream = KalshiSBEStream(
            KalshiClient(DEMO),
            auto_reconnect=True,
            backoff_base=0.001,
            backoff_max=0.002,
            connect_fn=fake_connect,
        )
        events = []

        async def handle(ev):
            events.append(ev)
            if isinstance(ev, ControlMessage) and ev.sid == 2:
                await stream.close()

        async with stream:
            await stream.subscribe(["trade"], market_tickers=["MKT-1"])
            await stream.run(handle)
        return events

    events = asyncio.run(scenario())
    assert [e.sid for e in events if isinstance(e, ControlMessage)] == [1, 2]
    assert len(ws2.sent) == 1
    assert ws2.sent[0]["cmd"] == "subscribe"
    assert ws2.sent[0]["params"] == {"channels": ["trade"], "market_tickers": ["MKT-1"]}


def test_ws_terminal_error_code_10_resubscribes():
    frames = [
        json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 11}}),
        json.dumps({"type": "error", "sid": 11, "msg": {"code": 10, "msg": "sync error"}}),
        json.dumps({"type": "unsubscribed", "sid": 11}),
        json.dumps({"id": 2, "type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 12}}),
    ]
    fake = FakeWS(frames)

    async def fake_connect(*args, **kwargs):
        return fake

    async def scenario():
        stream = KalshiSBEStream(KalshiClient(DEMO), auto_reconnect=False, connect_fn=fake_connect)
        async with stream:
            await stream.subscribe(["orderbook_delta"], market_tickers=["MKT-X"])
            async for _ in stream:
                pass
        return stream

    stream = asyncio.run(scenario())
    assert len(fake.sent) == 2
    assert fake.sent[1]["cmd"] == "subscribe"
    assert fake.sent[1]["params"] == {"channels": ["orderbook_delta"], "market_tickers": ["MKT-X"]}
    assert 12 in stream.active_subscriptions
    assert 11 not in stream.active_subscriptions


def test_ws_unsolicited_unsubscribed_resubscribes_and_empty_reconnect_exits():
    frames = [
        json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "cfbenchmarks_value_5hz", "sid": 5}}),
        # Unsolicited server eviction (no client unsubscribe() was called!)
        json.dumps({"type": "unsubscribed", "sid": 5}),
        json.dumps({"id": 2, "type": "subscribed", "msg": {"channel": "cfbenchmarks_value_5hz", "sid": 6}}),
    ]
    fake = FakeWS(frames)

    async def fake_connect(*args, **kwargs):
        return fake

    async def scenario():
        stream = KalshiSBEStream(KalshiClient(DEMO), auto_reconnect=False, connect_fn=fake_connect)
        async with stream:
            await stream.subscribe(["cfbenchmarks_value_5hz"], index_ids=["BRTI"])
            async for _ in stream:
                pass
        return stream

    stream = asyncio.run(scenario())
    assert stream.unsolicited_resubscribes == 1
    assert len(fake.sent) == 2
    assert fake.sent[1]["cmd"] == "subscribe"
    assert fake.sent[1]["params"] == {"channels": ["cfbenchmarks_value_5hz"], "index_ids": ["BRTI"]}
    assert 6 in stream.active_subscriptions

    # Client-initiated unsubscribe does NOT auto-resubscribe, and idle reconnect with empty saved exits cleanly
    ws_empty = FakeWS(
        [
            json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "trade", "sid": 9}}),
            json.dumps({"type": "unsubscribed", "sid": 9}),
            ConnectionClosedOK(Close(1006, "drop"), None),
        ]
    )
    connects = {"n": 0}

    async def fake_connect_empty(*args, **kwargs):
        connects["n"] += 1
        return ws_empty

    async def scenario_empty():
        stream2 = KalshiSBEStream(
            KalshiClient(DEMO),
            auto_reconnect=True,
            backoff_base=0.001,
            connect_fn=fake_connect_empty,
        )
        async with stream2:
            await stream2.subscribe(["trade"], market_tickers=["MKT-Z"])
            async for ev in stream2:
                if isinstance(ev, ControlMessage) and ev.type == "subscribed":
                    await stream2.unsubscribe(9)
        return stream2

    stream2 = asyncio.run(scenario_empty())
    assert stream2.unsolicited_resubscribes == 0
    assert connects["n"] == 1  # exited cleanly instead of spinning with saved=[]


def test_sbe_recorder_rotation_nonfinite_and_telemetry(tmp_path):
    telemetry_snapshots = []
    rec = SBERecorder(
        tmp_path,
        prefix="test",
        rotate_max_events=2,
        telemetry_interval_s=0.0,
        on_telemetry=telemetry_snapshots.append,
    )
    with rec:
        assert rec.record(ControlMessage("ok", 1, 1, {}, {})) is False
        rec.record(
            TradeEvent(1, 1, 1_700_000_000_000, None, "T-1", 10.0, 1_700_000_000_000, 0.55, "yes", False, str(UUID_A)),
            recv_ts_ms=1_700_000_000_012,
        )
        rec.record(
            CfBenchmarks5HzEvent(2, 1, 1_700_000_000_100, None, 1_700_000_000_090, 1_700_000_000_095, float("nan"), "BRTI", "{}"),
            recv_ts_ms=1_700_000_000_120,
        )
        rec.record(
            CfBenchmarks5HzEvent(2, 2, 1_700_000_000_200, None, 1_700_000_000_190, 1_700_000_000_195, float("inf"), "BRTI", "{}"),
            recv_ts_ms=1_700_000_000_230,
        )
        stats = rec.stats()

    files = sorted(tmp_path.glob("test_*.jsonl.gz"))
    assert len(files) == 2
    assert stats.events_written == 3
    assert stats.files_rotated == 1
    assert stats.events_by_type == {"TradeEvent": 1, "CfBenchmarks5HzEvent": 2}
    assert stats.latency_samples == 3
    assert stats.latency_ms_p50 == 20.0
    assert stats.latency_ms_max == 30.0

    rows = [row for f in files for row in iter_tape(f)]
    assert len(rows) == 3
    assert rows[0]["type"] == "TradeEvent"
    assert rows[0]["data"]["market_ticker"] == "T-1"
    assert rows[1]["data"]["value_usd"] == "NaN"
    assert rows[2]["data"]["value_usd"] == "inf"
