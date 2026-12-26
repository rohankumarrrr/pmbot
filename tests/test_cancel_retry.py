"""A cancel the exchange didn't carry out is sent again until the order is gone.

Real runner, shield and executor against a fake exchange, so each test asks what is
still resting on the exchange rather than what the runner believes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import Counter
from typing import Any, Awaitable, Callable

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot.kalshi import sbe
from pmbot.kalshi.async_exec import DEMO, AsyncKalshiExecutor
from pmbot.kalshi.client import KalshiClient
from pmbot.sbe_demo import DemoGateConfig, SBEDemoGateRunner, _LiveOrder

TICKER = "KXTEST-A-1"


class FakeExchange:
    """Resting orders plus the faults a test switches on."""

    def __init__(self) -> None:
        self.resting: dict[str, str] = {}
        self.shard: dict[str, int] = {}
        self.placed = 0
        self.down = False
        self.entry_errors: dict[str, str] = {}
        self.cancel_requests = 0
        self.leases_renewed: Counter[str] = Counter()

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        if request.method == "POST" and path.endswith("/portfolio/events/orders"):
            self.placed += 1
            order_id = f"ex-{self.placed}"
            self.resting[order_id] = body["client_order_id"]
            self.shard[order_id] = body.get("exchange_index", 0)
            return httpx.Response(201, json={"order": {"order_id": order_id, "status": "resting"}})
        if request.method == "POST" and path.endswith("/amend"):
            self.leases_renewed[path.split("/")[-2]] += 1
            return httpx.Response(200, json={})
        if request.method == "DELETE" and "/orders/" in path:
            self.cancel_requests += 1
            if self.down:
                return httpx.Response(503, text="service unavailable")
            if path.endswith("/batched"):
                return httpx.Response(200, json={"orders": [self._cancel_entry(o["order_id"]) for o in body["orders"]]})
            order_id = path.rsplit("/", 1)[-1]
            on_another_shard = self.shard.get(order_id, 0) != 0 and "market_ticker" not in request.url.params
            if on_another_shard or self.resting.pop(order_id, None) is None:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            return httpx.Response(200, json={"order_id": order_id, "reduced_by": "5.00", "ts_ms": 1})
        return httpx.Response(200, json={"orders": []})

    def _cancel_entry(self, order_id: str) -> dict[str, Any]:
        code = self.entry_errors.pop(order_id, None)
        if code is None and self.resting.pop(order_id, None) is None:
            code = "not_found"
        if code is None:
            return {"order_id": order_id, "reduced_by": "5.00", "ts_ms": 1}
        error = {"code": code, "message": code, "details": ""}
        return {"order_id": order_id, "reduced_by": "0.00", "ts_ms": None, "error": error}


class StubClient(KalshiClient):
    exchange: FakeExchange

    def balance(self) -> dict[str, Any]:
        return {"balance_breakdown": [{"exchange_index": 0, "balance": "250.0000"}], "portfolio_value_dollars": "0"}

    def orders(self, **_: Any) -> list[dict[str, Any]]:
        return [
            {"order_id": oid, "client_order_id": cid, "ticker": TICKER, "exchange_index": self.exchange.shard[oid]}
            for oid, cid in self.exchange.resting.items()
        ]

    def fills(self, **_: Any) -> list[dict[str, Any]]:
        return []

    def positions(self) -> list[dict[str, Any]]:
        return []


Scenario = Callable[[SBEDemoGateRunner, FakeExchange], Awaitable[None]]


def run_with_worker(tmp_path, scenario: Scenario, **cfg: Any) -> None:
    pem = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    exchange = FakeExchange()

    async def no_wait(_: float) -> None:
        await asyncio.sleep(0)

    async def main() -> None:
        client = StubClient(DEMO, key_id="k", private_key_pem=pem)
        client.exchange = exchange
        executor = AsyncKalshiExecutor(
            DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(exchange.handle), sleeper=no_wait
        )
        settings = {"cancel_retry_base_s": 0.01, "cancel_retry_max_s": 0.02, **cfg}
        runner = SBEDemoGateRunner(
            DemoGateConfig(db_path=str(tmp_path / "gate.sqlite"), **settings), sync_client=client, executor=executor
        )
        runner._shard_balances = {0: 500.0, 2: 500.0}
        stop = asyncio.Event()
        worker = asyncio.create_task(runner._cancel_worker_loop(stop))
        try:
            await scenario(runner, exchange)
        finally:
            stop.set()
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
            await executor.aclose()
            client.close()
            runner.store.close()

    asyncio.run(main())


async def until(condition: Callable[[], bool], timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.002)


async def place(runner: SBEDemoGateRunner, ticker: str = TICKER, *, shard: int = 0) -> _LiveOrder:
    order = await runner._place_live_order(
        engine="lip" if shard == 0 else "cry",
        ticker=ticker,
        side="no",
        price=0.50,
        contracts=5,
        exchange_index=shard,
        initial_queue_ahead=1000.0,
    )
    assert order is not None
    return order


def drain_queue_ahead(runner: SBEDemoGateRunner, clock: int, size: float) -> None:
    """The real toxic signal: the size queued ahead of our quote leaves the book."""
    delta = sbe.OrderbookDelta(
        sid=1, seq=None, sending_ts_ms=0, request_id=None, clock=clock, market_id=None, market_ticker=TICKER,
        price=0.50, delta=size, side="no", updated_ts_ms=None,
    )
    runner.books.book(TICKER).apply_delta(delta)
    runner.handle_main_event(delta)


def seed_book(runner: SBEDemoGateRunner) -> None:
    runner.books.book(TICKER).apply_snapshot(
        sbe.OrderbookSnapshot(
            sid=1, seq=None, sending_ts_ms=0, request_id=None, clock=1, market_id=None, market_ticker=TICKER,
            yes_levels=[(0.45, 1000.0)], no_levels=[(0.50, 1010.0)],
        )
    )


def order_row(runner: SBEDemoGateRunner, order: _LiveOrder) -> tuple[str, str | None]:
    return tuple(
        runner.store.con.execute(
            "SELECT status, cancel_reason FROM sbe_demo_orders WHERE client_order_id = ?", [order.client_order_id]
        ).fetchone()
    )


def cancel_errors(runner: SBEDemoGateRunner) -> list[dict[str, Any]]:
    rows = runner.store.con.execute("SELECT detail FROM sbe_demo_events WHERE kind = 'cancel_error' ORDER BY ts")
    return [json.loads(detail) for (detail,) in rows.fetchall()]


def test_cancel_that_fails_in_an_outage_lands_once_the_exchange_is_back(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        order = await place(runner)
        seed_book(runner)
        exchange.down = True
        drain_queue_ahead(runner, 2, -950.0)
        await until(lambda: exchange.cancel_requests >= 6)
        assert order.exchange_order_id in exchange.resting
        assert order_row(runner, order)[0] == "resting"

        exchange.down = False
        await until(lambda: not exchange.resting)
        await until(lambda: order.client_order_id not in runner.live_orders)
        assert order_row(runner, order) == ("cancelled", "queue_drained")
        assert runner.orders_cancelled == 1

    run_with_worker(tmp_path, scenario)


def test_lease_is_not_renewed_while_a_cancel_is_being_retried(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        doomed, healthy = await place(runner), await place(runner, "KXOTHER-B-1")
        seed_book(runner)
        exchange.down = True
        drain_queue_ahead(runner, 2, -950.0)
        await until(lambda: exchange.cancel_requests >= 3 and runner._cancel_queue.empty())

        doomed.expires_ts = healthy.expires_ts = time.time() + 60.0
        assert await runner._renew_due_leases_once() == 1
        assert exchange.leases_renewed == {healthy.exchange_order_id: 1}

    run_with_worker(tmp_path, scenario, cancel_retry_base_s=30.0, cancel_retry_max_s=30.0)


def test_order_refused_inside_a_successful_batch_reply_is_retried_not_marked_cancelled(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        kept, gone = await place(runner), await place(runner, "KXOTHER-B-1")
        exchange.entry_errors[kept.exchange_order_id] = "service_unavailable"
        runner._enqueue_cancel(kept.client_order_id, "ref_moved")
        runner._enqueue_cancel(gone.client_order_id, "ref_moved")

        await until(lambda: gone.client_order_id not in runner.live_orders)
        assert order_row(runner, gone)[0] == "cancelled"
        assert set(exchange.resting) == {kept.exchange_order_id}
        assert kept.client_order_id in runner.live_orders
        assert order_row(runner, kept)[0] == "resting"

        await until(lambda: not exchange.resting)
        await until(lambda: order_row(runner, kept)[0] == "cancelled")
        assert runner.orders_cancelled == 2

    run_with_worker(tmp_path, scenario, cancel_retry_base_s=0.2, cancel_retry_max_s=0.2)


def test_batch_entry_for_an_order_already_gone_is_closed_without_a_retry(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        first, second = await place(runner), await place(runner, "KXOTHER-B-1")
        exchange.resting.pop(first.exchange_order_id)
        runner._enqueue_cancel(first.client_order_id, "ref_moved")
        runner._enqueue_cancel(second.client_order_id, "ref_moved")
        await until(lambda: not runner.live_orders)
        await asyncio.sleep(0.05)
        assert exchange.cancel_requests == 1
        assert cancel_errors(runner) == []

    run_with_worker(tmp_path, scenario)


def test_cancel_reaches_an_order_on_another_shard(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        order = await place(runner, shard=2)
        runner._enqueue_cancel(order.client_order_id, "delta_cancel")
        await until(lambda: not runner.live_orders)
        assert exchange.resting == {}

        orphan = await place(runner, shard=2)
        runner.live_orders.clear()
        await runner._reconcile_once()
        assert orphan.exchange_order_id not in exchange.resting

    run_with_worker(tmp_path, scenario)


def test_retries_back_off_and_more_signals_do_not_add_requests(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        order = await place(runner)
        seed_book(runner)
        exchange.down = True
        drain_queue_ahead(runner, 2, -950.0)
        await until(lambda: len(cancel_errors(runner)) >= 6)
        waits = [event["retry_in_s"][order.client_order_id] for event in cancel_errors(runner)[:6]]
        assert waits == [0.01, 0.02, 0.04, 0.08, 0.15, 0.15]

        sent = exchange.cancel_requests
        for clock in range(3, 23):
            drain_queue_ahead(runner, clock, -1.0)
            runner._enqueue_cancel(order.client_order_id, "ref_moved")
        await asyncio.sleep(0.02)
        assert exchange.cancel_requests <= sent + runner.executor.max_cancel_retries

    run_with_worker(tmp_path, scenario, cancel_retry_base_s=0.01, cancel_retry_max_s=0.15)


def test_order_that_closes_while_its_retry_waits_is_left_alone(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        order = await place(runner)
        exchange.down = True
        runner._enqueue_cancel(order.client_order_id, "ref_moved")
        await until(lambda: len(cancel_errors(runner)) == 1)
        sent = exchange.cancel_requests

        runner.live_orders.pop(order.client_order_id)
        await until(lambda: order.client_order_id not in runner._pending_cancel_cids)
        assert exchange.cancel_requests == sent
        assert len(cancel_errors(runner)) == 1

    run_with_worker(tmp_path, scenario, cancel_retry_base_s=0.05, cancel_retry_max_s=0.05)


def test_reconcile_closes_an_order_the_exchange_dropped_while_its_cancel_was_failing(tmp_path):
    async def scenario(runner: SBEDemoGateRunner, exchange: FakeExchange) -> None:
        order = await place(runner)
        exchange.down = True
        runner._enqueue_cancel(order.client_order_id, "ref_moved")
        await until(lambda: len(cancel_errors(runner)) == 1)

        order.placed_ts -= 60.0
        await runner._reconcile_once()
        assert order.client_order_id in runner.live_orders
        assert runner.last_drift == 0

        exchange.resting.clear()
        await runner._reconcile_once()
        assert order.client_order_id not in runner.live_orders
        assert order_row(runner, order)[0] == "closed_on_exchange"

    run_with_worker(tmp_path, scenario, cancel_retry_base_s=30.0, cancel_retry_max_s=30.0)
