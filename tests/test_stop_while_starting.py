from __future__ import annotations

import asyncio
import json
import signal
import sqlite3
import threading
import time

import httpx
import pytest

from pmbot import sbe_demo
from pmbot.kalshi.async_exec import DEMO
from pmbot.kalshi.client import KalshiClient, KalshiError
from pmbot.sbe_demo import SBEDemoGateRunner
from pmbot.sbe_live import LiveSBEConfig, SBELiveRunner
from test_graceful_stop import (
    GROUPS, FakeExchange, SilentStream, _add_resting, _demo_runner, _executor, _pem, _statuses, _until, _with_offline_reads,
)


class Stream(SilentStream):
    opened: list["Stream"] = []

    async def __aenter__(self):
        Stream.opened.append(self)
        return await super().__aenter__()


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    Stream.opened = []
    monkeypatch.setattr(sbe_demo, "KalshiSBEStream", Stream)
    monkeypatch.setattr(sbe_demo, "MAX_STOP_READ_WAIT_S", 0.2)

    def unhandled(*_args) -> None:
        raise AssertionError("the stop would have killed the process")

    before = signal.signal(signal.SIGTERM, unhandled)
    yield
    signal.signal(signal.SIGTERM, before)


class HungRead:
    def __init__(self) -> None:
        self.started, self.release = threading.Event(), threading.Event()

    def __call__(self, _min_ts: int):
        self.started.set()
        self.release.wait(5)
        return set(), {}, {0: 500.0}, [], {}


def _live(tmp_path, exchange: FakeExchange, **cfg) -> tuple[SBELiveRunner, list[SBEDemoGateRunner]]:
    pem = _pem()
    live = SBELiveRunner(
        LiveSBEConfig(env="demo", db_path=str(tmp_path / "live.sqlite"), bankroll_usd=250.0, enable_weather=False, **cfg),
        sync_client=KalshiClient(DEMO, key_id="k", private_key_pem=pem),
        executor=_executor(exchange, pem),
    )
    built: list[SBEDemoGateRunner] = []
    build = live.build_execution_runner

    def build_with_offline_reads(**kwargs) -> SBEDemoGateRunner:
        built.append(_with_offline_reads(build(**kwargs), candidates=2))
        built[-1].cfg.enable_crypto = False
        return built[-1]

    live.build_execution_runner = build_with_offline_reads
    return live, built


def test_a_stop_during_the_first_read_cancels_what_is_resting_and_starts_nothing(tmp_path):
    exchange, read = FakeExchange(), HungRead()

    async def scenario() -> float:
        runner = _demo_runner(tmp_path, exchange, candidates=2)
        runner._reconcile_sync = read
        _add_resting(runner, exchange, 3)
        task = asyncio.create_task(runner.run())
        await _until(read.started.is_set)
        asked = time.monotonic()
        signal.raise_signal(signal.SIGTERM)
        await task
        return time.monotonic() - asked

    try:
        took_s = asyncio.run(scenario())
    finally:
        read.release.set()
    assert exchange.resting == {} and exchange.placed == []
    assert set(_statuses(tmp_path / "stop.sqlite").values()) == {"cancelled"}
    assert Stream.opened == [] and took_s < 3
    assert exchange.calls.count(("DELETE", f"{GROUPS}/og-1")) == 1


def test_a_stop_while_the_first_read_finds_an_order_nobody_tracks_still_cancels_it(tmp_path):
    exchange = FakeExchange()
    listed = threading.Event()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        cid = "sbe-lip-left-behind"
        exchange.resting["old-1"] = {"client_order_id": cid, "ticker": "KXOLD-T1", "exchange_index": 0}

        def read(_min_ts: int):
            listed.set()
            time.sleep(0.05)
            order = {"client_order_id": cid, "order_id": "old-1", "ticker": "KXOLD-T1", "created_time": "2026-01-01T00:00:00Z"}
            return {cid}, {cid: order}, {0: 500.0}, [], {}

        runner._reconcile_sync = read
        task = asyncio.create_task(runner.run())
        await _until(listed.is_set)
        signal.raise_signal(signal.SIGTERM)
        await task

    asyncio.run(scenario())
    assert exchange.resting == {} and exchange.placed == []


def test_a_stop_while_live_opens_its_order_groups_places_nothing(tmp_path):
    opening = asyncio.Event()

    class SlowGroups(FakeExchange):
        async def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == f"{GROUPS}/create":
                opening.set()
                await asyncio.sleep(0.05)
            return await super().__call__(request)

    exchange = SlowGroups()

    async def scenario() -> dict:
        live, _ = _live(tmp_path, exchange, enable_crypto=True)
        task = asyncio.create_task(live.run())
        await _until(opening.is_set)
        signal.raise_signal(signal.SIGTERM)
        return await task

    result = asyncio.run(scenario())
    assert result["halted_reason"] is None
    assert exchange.placed == [] and Stream.opened == []
    assert exchange.calls.count(("POST", f"{GROUPS}/create")) == 1
    assert exchange.calls.count(("DELETE", f"{GROUPS}/og-1")) == 1


def test_live_still_refuses_to_start_without_its_order_group(tmp_path):
    class NoGroups(FakeExchange):
        async def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == f"{GROUPS}/create":
                self.calls.append((request.method, request.url.path))
                return httpx.Response(400, json={"error": {"code": "invalid_parameters"}})
            return await super().__call__(request)

    exchange = NoGroups()
    live, _ = _live(tmp_path, exchange)
    with pytest.raises(Exception, match="invalid_parameters"):
        asyncio.run(live.run())
    assert exchange.placed == [] and Stream.opened == []


def test_live_whose_group_is_refused_still_fails_when_a_stop_arrives_meanwhile(tmp_path):
    opening = asyncio.Event()

    class SlowRefusal(FakeExchange):
        async def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == f"{GROUPS}/create":
                opening.set()
                await asyncio.sleep(0.05)
                return httpx.Response(400, json={"error": {"code": "invalid_parameters"}})
            return await super().__call__(request)

    async def scenario() -> None:
        live, _ = _live(tmp_path, SlowRefusal())
        task = asyncio.create_task(live.run())
        await _until(opening.is_set)
        signal.raise_signal(signal.SIGTERM)
        await task

    with pytest.raises(KalshiError, match="invalid_parameters"):
        asyncio.run(scenario())


def test_a_bot_started_halted_stops_while_a_read_never_answers(tmp_path):
    exchange, read = FakeExchange(), HungRead()

    async def scenario() -> tuple[dict, float]:
        live, _ = _live(tmp_path, exchange)
        live.risk.halt("test halt")
        build = live.build_execution_runner

        def build_with_hung_read(**kwargs) -> SBEDemoGateRunner:
            inner = build(**kwargs)
            inner._reconcile_sync = read
            return inner

        live.build_execution_runner = build_with_hung_read
        task = asyncio.create_task(live.run())
        await _until(read.started.is_set)
        asked = time.monotonic()
        signal.raise_signal(signal.SIGTERM)
        return await task, asked

    try:
        result, asked = asyncio.run(scenario())
        took_s = time.monotonic() - asked
    finally:
        read.release.set()
    assert took_s < 3
    assert result["started"] is False and result["halted_reason"] == "test halt"
    assert exchange.calls == []


def test_a_halted_bot_logs_a_failed_read_and_keeps_watching(tmp_path):
    exchange = FakeExchange()
    reads: list[int] = []

    async def scenario() -> list[str]:
        live, built = _live(tmp_path, exchange)
        live.risk.halt("test halt")
        build = live.build_execution_runner

        def build_with_failing_read(**kwargs) -> SBEDemoGateRunner:
            inner = build(**kwargs)
            inner.cfg.reconcile_s = 0.01

            def read(min_ts: int):
                reads.append(min_ts)
                raise RuntimeError("no answer")

            inner._reconcile_sync = read
            return inner

        live.build_execution_runner = build_with_failing_read
        task = asyncio.create_task(live.run())
        await _until(lambda: len(reads) >= 3)
        events = [r[0] for r in built[0].store.con.execute("SELECT kind FROM sbe_demo_events")]
        signal.raise_signal(signal.SIGTERM)
        await task
        return events

    assert asyncio.run(scenario()).count("reconcile_error") >= 2


def _left_by_the_last_run(runner: SBEDemoGateRunner, exchange: FakeExchange, n: int = 3) -> None:
    _add_resting(runner, exchange, n, group=None)
    runner.live_orders.clear()


def _events(db, kind: str) -> list:
    con = sqlite3.connect(db)
    try:
        details = [detail for (detail,) in con.execute("SELECT detail FROM sbe_demo_events WHERE kind = ?", [kind])]
        return [json.loads(detail) if detail.startswith("{") else detail for detail in details]
    finally:
        con.close()


def _hangs(read: HungRead) -> HungRead:
    return read


def _fails(read: HungRead):
    def answer(_min_ts: int):
        read.started.set()
        raise RuntimeError("no answer")
    return answer


@pytest.mark.parametrize("first_read", [_hangs, _fails])
def test_a_stop_before_the_orders_were_read_cancels_what_the_last_run_left(tmp_path, first_read):
    exchange, read = FakeExchange(), HungRead()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        runner._reconcile_sync = first_read(read)
        _left_by_the_last_run(runner, exchange)
        runner.store.con.execute(
            "INSERT INTO sbe_demo_orders SELECT 'sbe-lip-expired', 'gone', engine, ticker, side, price, contracts, closing, "
            "status, cancel_reason, place_rtt_ms, cancel_rtt_ms, placed_ts - 9000, expires_ts - 9000, closed_ts "
            "FROM sbe_demo_orders LIMIT 1")
        runner.store.commit()
        task = asyncio.create_task(runner.run())
        await _until(read.started.is_set)
        await asyncio.sleep(0.05)
        signal.raise_signal(signal.SIGTERM)
        await task

    try:
        asyncio.run(scenario())
    finally:
        read.release.set()
    db = tmp_path / "stop.sqlite"
    assert exchange.resting == {} and exchange.placed == []
    assert _statuses(db) == {f"sbe-lip-seed{i:04d}": "cancelled" for i in range(3)} | {"sbe-lip-expired": "resting"}
    assert [item["order_id"] for batch in exchange.cancel_batches for item in batch] == ["seed-0", "seed-1", "seed-2"]
    assert _events(db, "stop_before_orders_were_read") == [{"left_by_last_run": 3}]


def test_a_stop_before_the_orders_were_read_says_which_it_could_not_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr(sbe_demo, "MAX_STOP_CANCEL_S", 0.3)
    exchange, read = FakeExchange(), HungRead()
    exchange.cancel_override = lambda _items: httpx.Response(503, json={"error": {"code": "service_unavailable"}})

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        runner._reconcile_sync = read
        _left_by_the_last_run(runner, exchange, 2)
        task = asyncio.create_task(runner.run())
        await _until(read.started.is_set)
        signal.raise_signal(signal.SIGTERM)
        await task

    try:
        asyncio.run(scenario())
    finally:
        read.release.set()
    db = tmp_path / "stop.sqlite"
    [unconfirmed] = _events(db, "stop_unconfirmed")
    assert unconfirmed["orders"] == ["sbe-lip-seed0000", "sbe-lip-seed0001"]
    assert set(_statuses(db).values()) == {"resting"}


def test_an_order_whose_cancel_failed_in_the_first_read_is_cancelled_by_the_stop(tmp_path):
    exchange = FakeExchange()
    refusals: list[int] = []

    def refuse_twice(_items):
        if len(refusals) < 2:
            refusals.append(1)
            return httpx.Response(400, json={"error": {"code": "invalid_parameters"}})
        return None

    exchange.cancel_override = refuse_twice

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        _left_by_the_last_run(runner, exchange, 2)
        listing = {o["client_order_id"]: {**o, "order_id": oid} for oid, o in exchange.resting.items()}
        runner._reconcile_sync = lambda _min_ts: (set(listing), listing, {0: 500.0}, [], {})
        task = asyncio.create_task(runner.run())
        await _until(lambda: Stream.opened)
        assert len(exchange.resting) == 2
        signal.raise_signal(signal.SIGTERM)
        await task

    asyncio.run(scenario())
    assert exchange.resting == {}


def test_a_stop_after_a_good_read_does_not_cancel_the_last_runs_orders_again(tmp_path):
    exchange = FakeExchange()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        _left_by_the_last_run(runner, exchange)
        exchange.resting.clear()
        task = asyncio.create_task(runner.run())
        await _until(lambda: Stream.opened)
        signal.raise_signal(signal.SIGTERM)
        await task

    asyncio.run(scenario())
    assert exchange.cancel_batches == []
    assert _events(tmp_path / "stop.sqlite", "stop_before_orders_were_read") == []


def test_a_bot_started_halted_cancels_what_the_last_run_left_when_its_read_never_answers(tmp_path):
    exchange, read = FakeExchange(), HungRead()

    async def scenario() -> dict:
        live, _ = _live(tmp_path, exchange)
        live.risk.halt("test halt")
        build = live.build_execution_runner

        def build_with_hung_read(**kwargs) -> SBEDemoGateRunner:
            inner = build(**kwargs)
            inner._reconcile_sync = read
            _left_by_the_last_run(inner, exchange)
            return inner

        live.build_execution_runner = build_with_hung_read
        task = asyncio.create_task(live.run())
        await _until(read.started.is_set)
        signal.raise_signal(signal.SIGTERM)
        return await task

    try:
        result = asyncio.run(scenario())
    finally:
        read.release.set()
    assert result["started"] is False and exchange.resting == {}
    assert exchange.placed == [] and not any(path.startswith(GROUPS) for _, path in exchange.calls)


@pytest.mark.parametrize("found, read_s, trouble", [(60, 0.05, None), (4, 0.15, None), (3, 0.05, "one refused at first")])
def test_orders_only_the_first_read_knows_about_are_cancelled_by_the_stop(tmp_path, found, read_s, trouble):
    exchange, reading, refused = FakeExchange(), threading.Event(), []
    listing = {
        f"sbe-lip-unknown{i}": {
            "client_order_id": f"sbe-lip-unknown{i}", "order_id": f"old-{i}", "ticker": f"KXOLD{i}-T1", "exchange_index": 0}
        for i in range(found)}
    exchange.resting = {order["order_id"]: dict(order) for order in listing.values()}

    def slow_or_refused(_items):
        if trouble and len(refused) < 4:
            refused.append(1)
            return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
        return None

    exchange.cancel_override = slow_or_refused

    class OneAtATimeIsSlow(FakeExchange):
        async def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.method == "DELETE" and "/orders/old-" in request.url.path:
                await asyncio.sleep(0.05)
            return await exchange(request)

    def read(_min_ts: int):
        reading.set()
        time.sleep(read_s)
        return set(listing), listing, {0: 500.0}, [], {}

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, OneAtATimeIsSlow())
        runner._reconcile_sync = read
        task = asyncio.create_task(runner.run())
        await _until(reading.is_set)
        await asyncio.sleep(0.1)
        signal.raise_signal(signal.SIGTERM)
        await task

    asyncio.run(scenario())
    assert exchange.resting == {} and exchange.placed == []
    assert _events(tmp_path / "stop.sqlite", "stop_unconfirmed") == []


def _started_halted(tmp_path, read) -> SBELiveRunner:
    live, _ = _live(tmp_path, FakeExchange())
    live.risk.halt("test halt")
    build = live.build_execution_runner

    def build_with(**kwargs) -> SBEDemoGateRunner:
        inner = build(**kwargs)
        inner._reconcile_sync = read
        return inner

    live.build_execution_runner = build_with
    return live


def test_cancelling_a_halted_bots_task_leaves_nothing_running(tmp_path):
    read = HungRead()

    async def scenario() -> set:
        live = _started_halted(tmp_path, read)
        task = asyncio.create_task(live.run())
        await _until(read.started.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return asyncio.all_tasks() - {asyncio.current_task()}

    try:
        assert asyncio.run(scenario()) == set()
    finally:
        read.release.set()


def test_a_halted_bot_logs_a_read_that_fails_while_it_stops(tmp_path):
    started, fail = threading.Event(), threading.Event()

    def read(_min_ts: int):
        started.set()
        fail.wait(5)
        raise RuntimeError("no answer")

    async def scenario() -> None:
        live = _started_halted(tmp_path, read)
        task = asyncio.create_task(live.run())
        await _until(started.is_set)
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.02)
        fail.set()
        await task

    asyncio.run(scenario())
    assert len(_events(tmp_path / "live.sqlite", "reconcile_error")) == 1
