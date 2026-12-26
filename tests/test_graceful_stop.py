from __future__ import annotations

import asyncio
import json
import math
import random
import signal
import sqlite3
import threading
import time

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot import sbe_demo
from pmbot.kalshi.async_exec import AsyncKalshiExecutor, DEMO, WriteTokenBucket
from pmbot.kalshi.client import API_PREFIX, KalshiClient
from pmbot.sbe_demo import DemoGateConfig, SBEDemoGateRunner, _DaemonThreadExecutor, _LiveOrder
from pmbot.sbe_live import LiveSBEConfig, SBELiveRunner

ORDERS = f"{API_PREFIX}/portfolio/events/orders"
GROUPS = f"{API_PREFIX}/portfolio/order_groups"


def _pem() -> bytes:
    return Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


class FakeExchange:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.placed: list[dict] = []
        self.resting: dict[str, dict] = {}
        self.cancel_batches: list[list[dict]] = []
        self.triggered: set[str] = set()
        self.groups_work = True
        self.before_accept = None
        self.after_accept = None
        self.cancel_override = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else {}
        self.calls.append((method, path))
        if path == f"{GROUPS}/create":
            return httpx.Response(201, json={"order_group_id": f"og-{sum(p == path for _, p in self.calls)}"})
        if path.endswith("/trigger") or (method == "DELETE" and path.startswith(GROUPS)):
            gid = path.removeprefix(f"{GROUPS}/").split("/")[0]
            if not self.groups_work:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            if path.endswith("/trigger"):
                self.triggered.add(gid)
            self.resting = {k: o for k, o in self.resting.items() if o.get("order_group_id") != gid}
            return httpx.Response(200, json={})
        if (method, path) == ("POST", ORDERS):
            self.placed.append(body)
            order_id = f"ex-{len(self.placed)}"
            if self.before_accept is not None:
                await self.before_accept()
            if body.get("order_group_id") in self.triggered:
                return httpx.Response(400, json={"error": {"code": "order_group_triggered"}})
            self.resting[order_id] = body
            if self.after_accept is not None:
                return await self.after_accept()
            return httpx.Response(201, json={"order": {"order_id": order_id, "status": "resting"}})
        if (method, path) == ("DELETE", f"{ORDERS}/batched"):
            self.cancel_batches.append(body["orders"])
            if self.cancel_override is not None:
                response = self.cancel_override(body["orders"])
                if response is not None:
                    return response
            return httpx.Response(200, json={"orders": [self.cancel_entry(item) for item in body["orders"]]})
        if method == "DELETE" and path.startswith(f"{ORDERS}/"):
            item = {"order_id": path.rsplit("/", 1)[-1], **request.url.params}
            if self.cancel_override is not None:
                response = self.cancel_override([item])
                if response is not None:
                    return response
            entry = self.cancel_entry(item)
            return httpx.Response(404 if entry.get("error") else 200, json=entry)
        raise AssertionError(f"unexpected request {method} {path}")

    def cancel_entry(self, item: dict) -> dict:
        if not item.get("order_id"):
            return {"order_id": "", "error": {"code": "At_least_one_identifier_must_be_provided"}}
        for order_id, order in self.resting.items():
            if item.get("order_id") == order_id:
                if order.get("exchange_index", 0) == 0 or item.get("market_ticker") == order["ticker"]:
                    del self.resting[order_id]
                    return {
                        "order_id": order_id,
                        "client_order_id": order["client_order_id"],
                        "reduced_by": order.get("count", "2.00"),
                    }
        return {"order_id": item.get("order_id"), "error": {"code": "not_found"}}

    def lookup_orders(self, orders) -> tuple[dict[str, dict[str, dict]], list[str]]:
        read: dict[str, dict[str, dict]] = {o.ticker: {} for o in orders}
        for order_id, order in self.resting.items():
            if order["ticker"] in read:
                read[order["ticker"]][order["client_order_id"]] = {
                    "order_id": order_id,
                    "client_order_id": order["client_order_id"],
                    "ticker": order["ticker"],
                    "status": "resting",
                    "fill_count_fp": "0.00",
                }
        return read, []

    def sent_cancels(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] == "DELETE" or c[1].endswith("/trigger")]


class SilentStream:
    idle_reconnects = 0
    unsolicited_resubscribes = 0

    def __init__(self, *_args, **_kwargs) -> None:
        self.connected = False
        self._done = asyncio.Event()

    async def __aenter__(self):
        self.connected = True
        return self

    async def __aexit__(self, *_exc) -> None:
        self.connected = False

    async def subscribe(self, *_args, **_kwargs) -> None:
        pass

    async def close(self) -> None:
        self._done.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self._done.wait()
        raise StopAsyncIteration


async def _instant(_delay: float) -> None:
    await asyncio.sleep(0)


def _executor(exchange: FakeExchange, pem: bytes) -> AsyncKalshiExecutor:
    return AsyncKalshiExecutor(
        DEMO,
        key_id="k",
        private_key_pem=pem,
        transport=httpx.MockTransport(exchange),
        token_bucket=WriteTokenBucket(refill_per_sec=1e9, sleeper=_instant),
        sleeper=_instant,
    )


def _with_offline_reads(runner: SBEDemoGateRunner, candidates: int = 0) -> SBEDemoGateRunner:
    async def no_fee_guard() -> None:
        pass

    runner._run_fee_guard = no_fee_guard
    runner._shard_balances = {0: 500.0}
    runner._exchange_portfolio_value_usd = 0.0
    runner._refresh_balances_sync = lambda: {0: 500.0}
    runner._reconcile_sync = lambda _min_ts: (set(), {}, {0: 500.0}, [], {})
    runner._look_up_orders_sync = lambda orders: ({order.ticker: {} for order in orders}, [])
    runner._select_demo_lip_candidates_sync = lambda: [
        (f"KXFAKE{i}-T1", "no", 0.50, 4.0, 0.9 - 0.01 * i) for i in range(candidates)
    ]
    return runner


def _demo_runner(tmp_path, exchange: FakeExchange, candidates: int = 0, **cfg) -> SBEDemoGateRunner:
    pem = _pem()
    config = DemoGateConfig(
        db_path=str(tmp_path / "stop.sqlite"),
        bankroll_usd=200.0,
        min_free_cash_usd=10.0,
        enable_crypto=False,
        enable_weather=False,
        **cfg,
    )
    client = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
    runner = SBEDemoGateRunner(config, sync_client=client, executor=_executor(exchange, pem))
    runner = _with_offline_reads(runner, candidates)
    runner._look_up_orders_sync = exchange.lookup_orders
    return runner


def _add_resting(
    runner: SBEDemoGateRunner, exchange: FakeExchange, n: int, group: str | None = "og-1", shard: int = 0
) -> list[str]:
    cids = []
    for i in range(n):
        cid, order_id, ticker, now = f"sbe-lip-seed{i:04d}", f"seed-{i}", f"KXSEED{i}-T1", time.time()
        exchange.resting[order_id] = {
            "client_order_id": cid, "order_group_id": group, "ticker": ticker, "exchange_index": shard
        }
        runner.live_orders[cid] = _LiveOrder(
            cid, order_id, "lip", ticker, "no", 0.5, 2.0, 2.0, False, now, now + 900.0, exchange_index=shard
        )
        runner.store.upsert_order(
            client_order_id=cid, exchange_order_id=order_id, engine="lip", ticker=ticker, side="no",
            price=0.5, contracts=2.0, closing=False, status="resting", placed_ts=now, expires_ts=now + 900.0,
        )
        cids.append(cid)
    runner.store.commit()
    return cids


def _statuses(db) -> dict[str, str]:
    con = sqlite3.connect(db)
    try:
        return dict(con.execute("SELECT client_order_id, status FROM sbe_demo_orders").fetchall())
    finally:
        con.close()


async def _until(condition) -> None:
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(sbe_demo, "KalshiSBEStream", SilentStream)


def test_stop_cancels_and_exits_while_a_read_never_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(sbe_demo, "MAX_STOP_READ_WAIT_S", 0.05)
    exchange = FakeExchange()
    reading, release = threading.Event(), threading.Event()
    finished: list[bool] = []

    async def scenario() -> SBEDemoGateRunner:
        runner = _demo_runner(tmp_path, exchange)

        def hang() -> list:
            reading.set()
            release.wait(20)
            finished.append(True)
            return []

        runner._select_demo_lip_candidates_sync = hang
        task = asyncio.create_task(runner.run())
        await _until(reading.is_set)
        _add_resting(runner, exchange, 3)
        signal.raise_signal(signal.SIGTERM)
        await task
        return runner

    try:
        asyncio.run(scenario())
        assert finished == []
        assert exchange.resting == {}
        assert set(_statuses(tmp_path / "stop.sqlite").values()) == {"cancelled"}
        assert all(t.daemon for t in threading.enumerate() if t.name == "sbe-read")
    finally:
        release.set()


def test_no_order_goes_out_after_a_stop_and_one_accepted_after_the_first_cancels_is_cancelled(tmp_path):
    exchange = FakeExchange()
    exchange.groups_work = False
    cancels_before_accept: list[int] = []

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange, candidates=5)

        async def stop_mid_post() -> None:
            if len(exchange.placed) == 2:
                signal.raise_signal(signal.SIGTERM)
                await _until(lambda: exchange.cancel_batches)
                cancels_before_accept.append(len(exchange.sent_cancels()))

        exchange.before_accept = stop_mid_post
        await runner.run()
        assert runner.live_orders == {} and runner._unanswered_posts == {}

    asyncio.run(scenario())
    assert cancels_before_accept and cancels_before_accept[0] >= 1
    assert len(exchange.placed) == 2
    assert exchange.resting == {}
    assert [i["order_id"] for i in exchange.cancel_batches[0]] == ["ex-1"]
    assert [i["order_id"] for i in exchange.cancel_batches[-1]] == ["ex-2"]
    assert sorted(_statuses(tmp_path / "stop.sqlite").values()) == ["cancelled", "cancelled"]


def test_group_trigger_makes_the_exchange_refuse_the_order_under_way(tmp_path):
    exchange = FakeExchange()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange, candidates=5)

        async def stop_mid_post() -> None:
            signal.raise_signal(signal.SIGTERM)
            await _until(lambda: exchange.triggered)

        exchange.before_accept = stop_mid_post
        await runner.run()

    asyncio.run(scenario())
    assert len(exchange.placed) == 1
    assert exchange.resting == {} and exchange.cancel_batches == []
    assert _statuses(tmp_path / "stop.sqlite") == {}


@pytest.mark.parametrize("failure", ["timeout", "504"])
def test_order_that_was_never_answered_is_resolved_and_cancelled_by_order_id(tmp_path, failure):
    exchange = FakeExchange()
    exchange.groups_work = False

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange, candidates=1)
        runner._init_order_group = lambda: asyncio.sleep(0)

        async def stop_then_no_verdict() -> httpx.Response:
            signal.raise_signal(signal.SIGTERM)
            await _until(lambda: runner._stopping)
            if failure == "timeout":
                raise httpx.ReadTimeout("no answer")
            return httpx.Response(504, text="gateway timeout")

        exchange.after_accept = stop_then_no_verdict
        await runner.run()

    asyncio.run(scenario())
    cid = exchange.placed[0]["client_order_id"]
    assert exchange.cancel_batches == [[{"order_id": "ex-1", "market_ticker": "KXFAKE0-T1"}]]
    assert exchange.resting == {}
    assert _statuses(tmp_path / "stop.sqlite") == {cid: "cancelled"}


@pytest.mark.parametrize("failure", ["timeout", "504"])
@pytest.mark.parametrize("books_late", [True, False])
def test_a_stop_does_not_take_not_found_as_proof_for_an_order_it_only_just_sent(tmp_path, monkeypatch, failure, books_late):
    monkeypatch.setattr(sbe_demo, "MAY_STILL_BOOK_S", 1.5)
    exchange = FakeExchange()
    exchange.groups_work = False
    on_its_way: list[tuple[str, dict]] = []
    lookups = 0

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange, candidates=1)
        runner._init_order_group = lambda: asyncio.sleep(0)

        async def stop_then_no_verdict() -> httpx.Response:
            on_its_way.append(exchange.resting.popitem())
            signal.raise_signal(signal.SIGTERM)
            await _until(lambda: runner._stopping)
            if failure == "timeout":
                raise httpx.ReadTimeout("no answer")
            return httpx.Response(504, text="gateway timeout")

        def lookup_then_book_late(orders):
            nonlocal lookups
            lookups += 1
            answer = exchange.lookup_orders(orders)
            if books_late and on_its_way:
                exchange.resting.update([on_its_way.pop()])
            return answer

        exchange.after_accept = stop_then_no_verdict
        runner._look_up_orders_sync = lookup_then_book_late
        await runner.run()

    asyncio.run(scenario())
    assert exchange.resting == {} and lookups > 1
    if books_late:
        assert exchange.cancel_batches == [[{"order_id": "ex-1", "market_ticker": "KXFAKE0-T1"}]]
    else:
        assert exchange.cancel_batches == []
    assert set(_statuses(tmp_path / "stop.sqlite").values()) == {"cancelled" if books_late else "unanswered"}


def test_order_refused_with_4xx_during_a_stop_leaves_no_record(tmp_path):
    exchange = FakeExchange()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        runner._shard_order_groups[0] = "og-1"
        exchange.triggered.add("og-1")

        async def stop() -> None:
            runner._stopping = True

        exchange.before_accept = stop
        placed = await runner._place_live_order(engine="lip", ticker="KXFAKE-T1", side="no", price=0.5, contracts=4)
        assert placed is None and runner.live_orders == {} and runner._unanswered_posts == {}
        runner.store.close()

    asyncio.run(scenario())
    assert len(exchange.placed) == 1


def test_stopping_refuses_opening_and_closing_orders(tmp_path):
    exchange = FakeExchange()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        order = dict(engine="cls", ticker="KXFAKE-T1", side="yes", price=0.45, contracts=5)
        assert await runner._place_live_order(**order, closing=True) is not None
        runner._stopping = True
        for closing in (False, True):
            assert await runner._place_live_order(**order, closing=closing) is None
        runner.store.close()

    asyncio.run(scenario())
    assert len(exchange.placed) == 1


def test_order_whose_cancel_is_not_confirmed_is_kept_and_cancelled_again(tmp_path):
    exchange = FakeExchange()
    answers = [
        lambda _orders: httpx.Response(503),
        lambda _orders: httpx.Response(503),
        lambda _orders: httpx.Response(503),
        lambda orders: httpx.Response(200, json={"orders": [
            {"order_id": orders[0]["order_id"], "error": {"code": "not_found"}},
            {"order_id": orders[1]["order_id"], "error": {"code": "service_unavailable"}},
            {"order_id": orders[2]["order_id"], "reduced_by": "2.00"},
        ]}),
    ]
    exchange.cancel_override = lambda orders: answers.pop(0)(orders) if answers else None

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        a, b, c = _add_resting(runner, exchange, 3)
        assert await runner._cancel_tracked_orders_once() is False
        assert set(runner.live_orders) == {a, b, c}
        assert set(_statuses(runner.store.path).values()) == {"resting"}
        assert await runner._cancel_tracked_orders_once() is False
        assert set(runner.live_orders) == {b}
        assert _statuses(runner.store.path) == {a: "cancelled", b: "resting", c: "cancelled"}
        assert await runner._cancel_tracked_orders_once() is True
        assert _statuses(runner.store.path)[b] == "cancelled"
        sent, before = len(exchange.calls), _statuses(runner.store.path)
        assert await runner._cancel_tracked_orders_once() is True
        await runner.shutdown_own_orders()
        await runner.shutdown_own_orders()
        assert len(exchange.calls) == sent and _statuses(runner.store.path) == before
        runner.store.close()

    asyncio.run(scenario())
    assert [i["order_id"] for i in exchange.cancel_batches[-1]] == ["seed-1"]


class HaltedGuard:
    halted_reason = "daily_loss"
    consecutive_equity_breaches = 0

    def evaluate_equity(self, **_figures):
        return self.halted_reason


@pytest.mark.parametrize("stopping", [False, True])
def test_a_halt_keeps_an_order_whose_cancel_is_not_confirmed_and_cancels_it_at_the_next_check(tmp_path, stopping):
    exchange = FakeExchange()
    exchange.groups_work = False
    exchange.cancel_override = lambda _orders: httpx.Response(503)

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        cids = [*_add_resting(runner, exchange, 2, shard=2)]
        runner._reconcile_sync = lambda _min_ts: (set(cids), {}, {0: 500.0}, [], {})
        runner.risk_guard = HaltedGuard()
        runner._stopping = stopping
        await runner._reconcile_once()
        assert len(exchange.resting) == 2 and list(runner.live_orders) == cids
        assert _statuses(runner.store.path) == dict.fromkeys(cids, "resting")
        assert await runner._renew_due_leases_once(time.time() + 1e6) == 0

        exchange.cancel_override = None
        await runner._reconcile_once()
        assert exchange.resting == {} and not runner.live_orders
        assert _statuses(runner.store.path) == dict.fromkeys(cids, "cancelled")
        runner.store.close()

    asyncio.run(scenario())


def test_failed_cancel_waiting_an_hour_for_its_retry_is_sent_at_once_by_the_stop(tmp_path):
    exchange = FakeExchange()
    exchange.groups_work = False
    exchange.cancel_override = lambda _orders: httpx.Response(503)

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange, cancel_retry_base_s=3600.0, cancel_retry_max_s=3600.0)
        task = asyncio.create_task(runner.run())
        await _until(lambda: runner._main_ws is not None and runner._main_ws.connected)
        doomed, other = _add_resting(runner, exchange, 2)
        runner._enqueue_cancel(doomed, "queue_drained")
        await _until(lambda: runner._cancel_failures.get(doomed) == 1)
        assert set(exchange.resting) == {"seed-0", "seed-1"} and runner._cancel_queue.empty()
        exchange.cancel_override = None
        signal.raise_signal(signal.SIGTERM)
        await task
        assert runner._pending_cancel_cids == set() and runner._cancel_failures == {}

    asyncio.run(scenario())
    assert exchange.resting == {}
    assert [[i["order_id"] for i in batch] for batch in exchange.cancel_batches] == [["seed-0", "seed-1"]]
    assert set(_statuses(tmp_path / "stop.sqlite").values()) == {"cancelled"}


def test_stop_reaches_orders_on_another_shard(tmp_path):
    exchange = FakeExchange()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        _add_resting(runner, exchange, 3, shard=2)
        assert await runner._cancel_tracked_orders_once() is True
        runner.store.close()

    asyncio.run(scenario())
    assert exchange.resting == {}


def test_fill_that_lands_during_the_cancel_is_not_recorded_as_cancelled(tmp_path):
    exchange = FakeExchange()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        cid, other = _add_resting(runner, exchange, 2)

        def fill_first(_orders) -> None:
            runner.live_orders.pop(cid)
            runner.store.mark_order_closed(cid, status="filled")

        exchange.cancel_override = fill_first
        assert await runner._cancel_tracked_orders_once() is True
        assert _statuses(runner.store.path) == {cid: "filled", other: "cancelled"}
        runner.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["request fails", "orders refused"])
def test_stop_gives_up_at_its_deadline_and_never_records_an_open_order_as_cancelled(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(sbe_demo, "MAX_STOP_CANCEL_S", 0.05)
    monkeypatch.setattr(sbe_demo, "MAX_STOP_READ_WAIT_S", 0.05)
    exchange = FakeExchange()
    exchange.groups_work = False
    exchange.cancel_override = lambda orders: httpx.Response(503) if failure == "request fails" else httpx.Response(
        200, json={"orders": [{"order_id": o["order_id"], "error": {"code": "service_unavailable"}} for o in orders]}
    )

    async def scenario() -> list[str]:
        runner = _demo_runner(tmp_path, exchange)
        task = asyncio.create_task(runner.run())
        await _until(lambda: runner._main_ws is not None and runner._main_ws.connected)
        cids = _add_resting(runner, exchange, 2, group=None)
        signal.raise_signal(signal.SIGTERM)
        await task
        return cids

    cids = asyncio.run(scenario())
    con = sqlite3.connect(tmp_path / "stop.sqlite")
    (detail,), = con.execute("SELECT detail FROM sbe_demo_events WHERE kind = 'stop_unconfirmed'").fetchall()
    con.close()
    left = json.loads(detail)
    assert left["resting"] == 2 and left["orders"] == cids and left["unanswered"] == []
    assert left["last_expiry_ts"] > time.time()
    assert len(exchange.resting) == 2 and _statuses(tmp_path / "stop.sqlite") == dict.fromkeys(cids, "resting")


@pytest.mark.parametrize("resting", [0, 8, 120])
def test_healthy_stop_asked_for_twice_sends_each_cancel_once(tmp_path, resting):
    exchange = FakeExchange()

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        task = asyncio.create_task(runner.run())
        await _until(lambda: runner._main_ws is not None and runner._main_ws.connected)
        _add_resting(runner, exchange, resting)
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGTERM)
        await task

    asyncio.run(scenario())
    sent = exchange.sent_cancels()
    assert sent.count(("PUT", f"{GROUPS}/og-1/trigger")) == 1
    assert sent.count(("DELETE", f"{GROUPS}/og-1")) == 1
    assert sent.count(("DELETE", f"{ORDERS}/batched")) == math.ceil(resting / 50)
    assert len(sent) == 2 + math.ceil(resting / 50)


def test_duration_end_and_task_cancellation_cancel_every_order(tmp_path):
    for how in ("duration", "cancelled"):
        exchange = FakeExchange()
        (tmp_path / how).mkdir()

        async def scenario() -> None:
            runner = _demo_runner(
                tmp_path / how, exchange, candidates=3, duration_s=0.2 if how == "duration" else None
            )
            task = asyncio.create_task(runner.run())
            await _until(lambda: len(runner.live_orders) == 3)
            if how == "duration":
                await task
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        asyncio.run(scenario())
        assert len(exchange.placed) == 3 and exchange.resting == {}
        assert ("DELETE", f"{GROUPS}/og-1") in exchange.calls
        assert set(_statuses(tmp_path / how / "stop.sqlite").values()) == {"cancelled"}


def test_live_runner_stop_covers_both_shard_groups(tmp_path):
    exchange = FakeExchange()
    pem = _pem()

    async def scenario() -> dict:
        live = SBELiveRunner(
            LiveSBEConfig(env="demo", db_path=str(tmp_path / "live.sqlite"), bankroll_usd=250.0, enable_weather=False, enable_crypto=True),
            sync_client=KalshiClient(DEMO, key_id="k", private_key_pem=pem),
            executor=_executor(exchange, pem),
        )
        built: list[SBEDemoGateRunner] = []
        build = live.build_execution_runner

        def build_with_offline_reads() -> SBEDemoGateRunner:
            built.append(_with_offline_reads(build(), candidates=2))
            built[0].cfg.enable_crypto = False
            return built[0]

        live.build_execution_runner = build_with_offline_reads
        task = asyncio.create_task(live.run())
        await _until(lambda: built and len(built[0].live_orders) == 2)
        signal.raise_signal(signal.SIGTERM)
        return await task

    result = asyncio.run(scenario())
    assert result["halted_reason"] is None and result["resting"] == 0
    assert exchange.resting == {} and len(exchange.placed) == 2
    for gid in ("og-1", "og-2"):
        assert exchange.calls.count(("PUT", f"{GROUPS}/{gid}/trigger")) == 1
        assert exchange.calls.count(("DELETE", f"{GROUPS}/{gid}")) == 1


def test_only_confirmed_orders_are_closed_against_a_plain_reference(tmp_path):
    rng = random.Random(7)
    errors = [None, None, {"code": "not_found"}, {"code": "service_unavailable"}, "not_found", "too_many_requests"]
    lookup_modes = ["resting", "executed", "canceled", "missing", "error"]
    exchange = FakeExchange()
    verdicts: dict[str, object] = {}
    lookup_state: dict[str, tuple[str, str]] = {}
    exchange.cancel_override = lambda orders: httpx.Response(200, json={"orders": [
        {
            "order_id": o["order_id"],
            "reduced_by": "0.00" if verdicts[o["order_id"]] else "2.00",
            "error": verdicts[o["order_id"]],
        }
        for o in orders
    ]})

    def fake_lookup(orders):
        read: dict[str, dict[str, dict]] = {}
        errs: list[str] = []
        for o in orders:
            mode, oid = lookup_state[o.client_order_id]
            if mode == "error":
                errs.append(f"lookup failed for {o.ticker}")
                continue
            bucket = read.setdefault(o.ticker, {})
            if mode == "resting":
                bucket[o.client_order_id] = {"order_id": oid, "client_order_id": o.client_order_id, "status": "resting", "fill_count_fp": "0.00"}
            elif mode == "executed":
                bucket[o.client_order_id] = {"order_id": oid, "client_order_id": o.client_order_id, "status": "executed", "fill_count_fp": "2.00"}
            elif mode == "canceled":
                bucket[o.client_order_id] = {"order_id": oid, "client_order_id": o.client_order_id, "status": "canceled", "fill_count_fp": "0.00"}
        return read, errs

    async def scenario() -> None:
        runner = _demo_runner(tmp_path, exchange)
        runner._look_up_orders_sync = fake_lookup
        for _ in range(60):
            runner.store.con.execute("DELETE FROM sbe_demo_orders")
            runner.live_orders.clear()
            runner._fills_awaited.clear()
            cids = _add_resting(runner, exchange, rng.randrange(0, 70))
            verdicts.clear()
            lookup_state.clear()
            open_ids: set[str] = set()
            expected_status: dict[str, str] = {}
            for cid in cids:
                order = runner.live_orders[cid]
                real_oid = order.exchange_order_id
                error = verdicts[real_oid] = rng.choice(errors)
                code = error["code"] if isinstance(error, dict) else error
                if rng.random() < 0.2:
                    order.exchange_order_id = ""
                    mode = rng.choice(lookup_modes)
                    lookup_state[cid] = (mode, real_oid)
                    may_still_book = rng.random() < 0.5
                    if not may_still_book:
                        order.placed_ts -= sbe_demo.MAY_STILL_BOOK_S + 1.0
                    if mode == "error":
                        open_ids.add(cid)
                        expected_status[cid] = "resting"
                    elif mode == "missing":
                        if may_still_book:
                            open_ids.add(cid)
                            expected_status[cid] = "resting"
                        else:
                            expected_status[cid] = "unanswered"
                    elif mode == "executed":
                        expected_status[cid] = "unanswered"
                    elif mode == "canceled":
                        expected_status[cid] = "canceled"
                    else:  # resting -> resolved to real_oid and cancelled via batch_cancel_orders
                        if code not in (None, "not_found"):
                            open_ids.add(cid)
                            expected_status[cid] = "resting"
                        elif code == "not_found":
                            expected_status[cid] = "unanswered"
                        else:
                            expected_status[cid] = "cancelled"
                else:
                    if code not in (None, "not_found"):
                        open_ids.add(cid)
                        expected_status[cid] = "resting"
                    else:
                        expected_status[cid] = "cancelled"
            assert await runner._cancel_tracked_orders_once() is (not open_ids)
            assert set(runner.live_orders) == open_ids
            assert _statuses(runner.store.path) == expected_status
        runner.store.close()

    asyncio.run(scenario())


def test_daemon_thread_executor_returns_results_and_never_joins():
    release = threading.Event()

    async def scenario() -> None:
        asyncio.get_running_loop().set_default_executor(_DaemonThreadExecutor())
        assert await asyncio.to_thread(lambda a, b: a + b, 2, b=3) == 5
        with pytest.raises(ZeroDivisionError):
            await asyncio.to_thread(lambda: 1 // 0)
        hung = asyncio.create_task(asyncio.to_thread(release.wait, 20))
        await asyncio.sleep(0.01)
        hung.cancel()

    try:
        asyncio.run(scenario())
        hung = [t for t in threading.enumerate() if t.name == "sbe-read"]
        assert len(hung) == 1 and hung[0].daemon
    finally:
        release.set()
