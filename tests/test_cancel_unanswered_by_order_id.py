from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import httpx
import pytest

from pmbot import sbe_demo
from pmbot.kalshi.async_exec import DEMO, BatchCancelItem
from pmbot.kalshi.client import KalshiClient
from pmbot.sbe_demo import MAY_STILL_BOOK_S, DemoGateConfig, SBEDemoGateRunner, _LiveOrder
from test_graceful_stop import SilentStream, _add_resting, _executor, _pem, _until
from test_unrecorded_positions import Exchange, events, place_and_lose_the_answer, reconciles, status_of


class StrictKalshiExchange(Exchange):
    """Matches Kalshi V2 batch-cancel semantics: rejects missing order_id and omits client_order_id in responses."""

    def cancel_entry(self, item: dict) -> dict:
        if not item.get("order_id"):
            return {"order_id": "", "error": {"code": "At_least_one_identifier_must_be_provided"}}
        entry = super().cancel_entry(item)
        entry.pop("client_order_id", None)
        return entry

    def read(self, request: httpx.Request) -> httpx.Response:
        resp = super().read(request)
        if request.url.path.endswith("/portfolio/orders") and resp.status_code == 200:
            payload = resp.json()
            for row in payload.get("orders", []):
                order = self.orders.get(row["order_id"], {})
                row["exchange_index"] = order.get("exchange_index", 0)
            return httpx.Response(200, json=payload)
        return resp


def _make_runner(tmp_path, exchange: StrictKalshiExchange, **cfg) -> SBEDemoGateRunner:
    pem = _pem()
    config = DemoGateConfig(
        **{
            **dict(
                db_path=str(tmp_path / "strict.sqlite"),
                bankroll_usd=200.0,
                min_free_cash_usd=0.0,
                max_quote_usd=25.0,
                contracts_per_side=50,
                enable_crypto=False,
                enable_weather=False,
            ),
            **cfg,
        }
    )
    client = KalshiClient(
        DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(exchange.read), max_rps=10000
    )
    runner = SBEDemoGateRunner(config, sync_client=client, executor=_executor(exchange, pem))
    runner._shard_balances = {0: 500.0}
    runner._exchange_portfolio_value_usd = 0.0
    runner._refresh_balances_sync = lambda: {0: 500.0}
    runner._select_demo_lip_candidates_sync = lambda: []

    async def no_fee_guard() -> None:
        pass

    runner._run_fee_guard = no_fee_guard
    return runner


def _order_row(db_path, coid: str) -> tuple[str, str]:
    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT status, COALESCE(exchange_order_id, '') FROM sbe_demo_orders WHERE client_order_id = ?", [coid]
        ).fetchone()
        assert row is not None
        return str(row[0]), str(row[1])
    finally:
        con.close()


def test_batch_cancel_item_requires_order_id_and_omits_client_order_id():
    with pytest.raises(ValueError, match="order_id"):
        BatchCancelItem()
    with pytest.raises(ValueError, match="order_id"):
        BatchCancelItem(client_order_id="sbe-lip-abc", market_ticker="KXFAKE-T1")
    payload = BatchCancelItem(order_id="ex-1", client_order_id="sbe-lip-abc", market_ticker="KXFAKE-T1").to_payload()
    assert payload == {"order_id": "ex-1", "market_ticker": "KXFAKE-T1"}


def test_shutdown_with_executed_unanswered_order_does_not_spam_cancel_error_or_stall(tmp_path, monkeypatch):
    """Reproduces drill Case 9: unanswered order filled before shutdown must resolve via lookup without cancel_error."""
    monkeypatch.setattr(sbe_demo, "KalshiSBEStream", SilentStream)
    monkeypatch.setattr(sbe_demo, "MAX_STOP_CANCEL_S", 0.4)
    monkeypatch.setattr(sbe_demo, "MAX_STOP_READ_WAIT_S", 0.2)
    exchange = StrictKalshiExchange()
    exchange.groups_work = False

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        coid = await place_and_lose_the_answer(bot, exchange, filled=50.0)
        bot.store.close()

        # Simulate a running bot receiving SIGTERM while the unanswered order is still unresolved.
        stopping = _make_runner(tmp_path, exchange)
        stopping._orders_were_read = True
        stopping._stopping = True
        stopping._track_orders_the_ledger_lists()
        started = time.monotonic()
        await stopping._cancel_then_end_tasks([])
        elapsed = time.monotonic() - started
        cancel_errs = events(stopping, "cancel_error")
        unconfirmed = events(stopping, "stop_unconfirmed")
        status_after_stop, ex_id_after_stop = _order_row(stopping.store.path, coid)
        stopping.store.close()

        # After restart, the bot must still sync the 50-contract fill and settle cleanly.
        restarted = _make_runner(tmp_path, exchange)
        await reconciles(restarted, 2)
        pos = restarted.net_positions.get("KXFAKE-T1", 0.0)
        awaited = dict(restarted._fills_awaited)
        final_status = status_of(restarted, coid)
        restarted.store.close()
        return elapsed, cancel_errs, unconfirmed, status_after_stop, ex_id_after_stop, pos, awaited, final_status

    elapsed, cancel_errs, unconfirmed, status_after_stop, ex_id_after_stop, pos, awaited, final_status = asyncio.run(
        scenario()
    )
    assert cancel_errs == []
    assert unconfirmed == []
    assert exchange.cancel_batches == []
    assert elapsed < 0.3
    assert status_after_stop == "unanswered"
    assert ex_id_after_stop == "ex-1"
    assert pos == -50.0
    assert awaited == {}
    assert final_status == "filled"


def test_shutdown_resolves_resting_unanswered_order_and_cancels_by_real_order_id(tmp_path):
    """When order groups fail, a resting unanswered order is looked up by client_order_id and cancelled by order_id."""
    exchange = StrictKalshiExchange()
    exchange.groups_work = False

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        coid = await place_and_lose_the_answer(bot, exchange, filled=0.0)
        bot.store.close()

        stopping = _make_runner(tmp_path, exchange)
        stopping._stopping = True
        stopping._track_orders_the_ledger_lists()
        done = await stopping._cancel_tracked_orders_once()
        cancel_errs = events(stopping, "cancel_error")
        row = _order_row(stopping.store.path, coid)
        awaited = dict(stopping._fills_awaited)
        stopping.store.close()
        return done, cancel_errs, row, awaited

    done, cancel_errs, (status, ex_id), awaited = asyncio.run(scenario())
    assert done is True
    assert cancel_errs == []
    assert exchange.resting == {}
    assert exchange.cancel_batches == [[{"order_id": "ex-1", "market_ticker": "KXFAKE-T1"}]]
    assert status == "cancelled"
    assert ex_id == "ex-1"
    assert awaited == {}


def test_shutdown_partial_fill_on_unanswered_order_cancels_remainder_and_preserves_fill_sync(tmp_path):
    """With Kalshi response omitting client_order_id, partial-fill cancel keeps status unanswered until restart syncs fill."""
    exchange = StrictKalshiExchange()
    exchange.groups_work = False

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        coid = await place_and_lose_the_answer(bot, exchange, filled=20.0)
        bot.store.close()

        stopping = _make_runner(tmp_path, exchange)
        stopping._stopping = True
        stopping._track_orders_the_ledger_lists()
        done = await stopping._cancel_tracked_orders_once()
        cancel_errs = events(stopping, "cancel_error")
        stop_row = _order_row(stopping.store.path, coid)
        stopping.store.close()

        restarted = _make_runner(tmp_path, exchange)
        await reconciles(restarted, 2)
        pos = restarted.net_positions.get("KXFAKE-T1", 0.0)
        awaited = dict(restarted._fills_awaited)
        final_status = status_of(restarted, coid)
        restarted.store.close()
        return done, cancel_errs, stop_row, pos, awaited, final_status

    done, cancel_errs, (stop_status, stop_ex_id), pos, awaited, final_status = asyncio.run(scenario())
    assert done is True
    assert cancel_errs == []
    assert exchange.resting == {}
    assert exchange.cancel_batches == [[{"order_id": "ex-1", "market_ticker": "KXFAKE-T1"}]]
    assert stop_status == "unanswered"
    assert stop_ex_id == "ex-1"
    assert pos == -20.0
    assert awaited == {}
    assert final_status == "canceled"


def test_shutdown_waits_for_not_yet_booked_order_then_stops_cleanly_after_booking_window(tmp_path):
    exchange = StrictKalshiExchange()
    exchange.groups_work = False

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        coid = await place_and_lose_the_answer(bot, exchange, booked=False)
        bot._stopping = True
        bot._track_orders_the_ledger_lists()

        first = await bot._cancel_tracked_orders_once()
        still_tracked = coid in bot.live_orders
        bot.live_orders[coid].placed_ts -= MAY_STILL_BOOK_S + 1.0
        second = await bot._cancel_tracked_orders_once()
        after_tracked = coid in bot.live_orders
        cancel_errs = events(bot, "cancel_error")
        status, _ = _order_row(bot.store.path, coid)
        bot.store.close()
        return first, still_tracked, second, after_tracked, cancel_errs, status

    first, still_tracked, second, after_tracked, cancel_errs, status = asyncio.run(scenario())
    assert first is False and still_tracked is True
    assert second is True and after_tracked is False
    assert cancel_errs == []
    assert exchange.cancel_batches == []
    assert status == "unanswered"


def test_shutdown_lookup_error_keeps_unanswered_order_while_cancelling_known_orders_in_parallel(tmp_path):
    exchange = StrictKalshiExchange()
    exchange.groups_work = False

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        unanswered_coid = await place_and_lose_the_answer(bot, exchange, filled=0.0)
        known_cids = _add_resting(bot, exchange, 2)
        bot._stopping = True
        bot._track_orders_the_ledger_lists()
        exchange.refused.add("orders")

        done = await bot._cancel_tracked_orders_once()
        remaining_live = set(bot.live_orders)
        lookup_errs = events(bot, "order_lookup_error")
        cancel_errs = events(bot, "cancel_error")
        known_statuses = {c: _order_row(bot.store.path, c)[0] for c in known_cids}
        unanswered_status, _ = _order_row(bot.store.path, unanswered_coid)
        bot.store.close()
        return done, remaining_live, unanswered_coid, lookup_errs, cancel_errs, known_statuses, unanswered_status

    done, remaining_live, unanswered_coid, lookup_errs, cancel_errs, known_statuses, unanswered_status = asyncio.run(
        scenario()
    )
    assert done is False
    assert remaining_live == {unanswered_coid}
    assert len(lookup_errs) == 1
    assert cancel_errs == []
    assert set(known_statuses.values()) == {"cancelled"}
    assert unanswered_status == "unanswered"
    assert sorted(i["order_id"] for batch in exchange.cancel_batches for i in batch) == ["seed-0", "seed-1"]


def test_cancel_worker_loop_resolves_missing_order_id_instead_of_false_closing(tmp_path):
    """_cancel_worker_loop must resolve missing exchange_order_id via lookup (never drop a resting order on API rejection)."""
    exchange = StrictKalshiExchange()

    async def scenario():
        bot = _make_runner(tmp_path, exchange, cancel_retry_base_s=0.02, cancel_retry_max_s=0.05)
        now = time.time()

        # Case A: resting order whose exchange_order_id is missing — lookup fails first, then succeeds and cancels by order_id.
        cid_rest = "sbe-lip-missingid-rest"
        exchange.resting["ex-rest"] = {
            "client_order_id": cid_rest,
            "ticker": "KXFAKE-T1",
            "side": "ask",
            "count": "4.00",
            "exchange_index": 0,
        }
        exchange.orders["ex-rest"] = {**exchange.resting["ex-rest"], "status": "resting", "filled": 0.0}
        bot.live_orders[cid_rest] = _LiveOrder(
            cid_rest, "", "lip", "KXFAKE-T1", "no", 0.5, 4.0, 4.0, False, now, now + 900.0
        )
        bot.store.upsert_order(
            client_order_id=cid_rest,
            exchange_order_id="",
            engine="lip",
            ticker="KXFAKE-T1",
            side="no",
            price=0.5,
            contracts=4.0,
            closing=False,
            status="resting",
            placed_ts=now,
            expires_ts=now + 900.0,
        )

        # Case B: already-executed order whose exchange_order_id is missing — must keep fill tracking / unanswered.
        cid_exec = "sbe-lip-missingid-exec"
        exchange.orders["ex-exec"] = {
            "client_order_id": cid_exec,
            "ticker": "KXFAKE-T2",
            "side": "ask",
            "count": "4.00",
            "exchange_index": 0,
            "status": "executed",
            "filled": 4.0,
        }
        bot.live_orders[cid_exec] = _LiveOrder(
            cid_exec, "", "lip", "KXFAKE-T2", "no", 0.5, 4.0, 4.0, False, now, now + 900.0
        )
        bot.store.upsert_order(
            client_order_id=cid_exec,
            exchange_order_id="",
            engine="lip",
            ticker="KXFAKE-T2",
            side="no",
            price=0.5,
            contracts=4.0,
            closing=False,
            status="resting",
            placed_ts=now,
            expires_ts=now + 900.0,
        )
        bot.store.commit()

        stop = asyncio.Event()
        worker = asyncio.create_task(bot._cancel_worker_loop(stop))
        try:
            exchange.refused.add("orders")
            bot._enqueue_cancel(cid_rest, "queue_drained")
            await _until(lambda: bot._cancel_failures.get(cid_rest, 0) >= 1)
            # While lookup fails, the resting order must NOT be falsely closed or removed from live_orders!
            assert cid_rest in bot.live_orders
            assert "ex-rest" in exchange.resting

            exchange.refused.discard("orders")
            bot._enqueue_cancel(cid_exec, "queue_drained")
            await _until(lambda: cid_rest not in bot.live_orders and cid_exec not in bot.live_orders)
        finally:
            stop.set()
            await worker

        rest_row = _order_row(bot.store.path, cid_rest)
        exec_row = _order_row(bot.store.path, cid_exec)
        exec_awaited = cid_exec in bot._fills_awaited
        bot.store.close()
        return rest_row, exec_row, exec_awaited

    rest_row, exec_row, exec_awaited = asyncio.run(scenario())
    assert exchange.resting == {}
    assert any(path.endswith("/ex-rest") for method, path in exchange.sent_cancels() if method == "DELETE")
    assert all("order_id" in item and "client_order_id" not in item for batch in exchange.cancel_batches for item in batch)
    assert rest_row == ("cancelled", "ex-rest")
    assert exec_row == ("unanswered", "ex-exec")
    assert exec_awaited is True


def test_unattributed_batch_cancel_error_keeps_unconfirmed_orders_open(tmp_path):
    """If the exchange ever returns an error entry with an empty order_id, unconfirmed orders stay open and retry."""
    exchange = StrictKalshiExchange()
    exchange.cancel_override = lambda orders: httpx.Response(
        200,
        json={
            "orders": [
                {"order_id": orders[0]["order_id"], "reduced_by": "2.00"},
                {"order_id": "", "error": {"code": "At_least_one_identifier_must_be_provided"}},
            ]
        },
    )

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        cid_ok, cid_bad = _add_resting(bot, exchange, 2)
        done = await bot._cancel_tracked_orders_once()
        remaining = set(bot.live_orders)
        ok_status, _ = _order_row(bot.store.path, cid_ok)
        bad_status, _ = _order_row(bot.store.path, cid_bad)
        bot.store.close()
        return done, remaining, cid_bad, ok_status, bad_status

    done, remaining, cid_bad, ok_status, bad_status = asyncio.run(scenario())
    assert done is False
    assert remaining == {cid_bad}
    assert ok_status == "cancelled"
    assert bad_status == "resting"


def test_concurrent_worker_and_shutdown_do_not_overwrite_status_or_drop_disjoint_orders(tmp_path):
    """Concurrent worker + shutdown cancel must not overwrite 'unanswered' with 'cancelled' or drop disjoint orders."""
    exchange = StrictKalshiExchange()
    exchange.groups_work = False
    lookup_started = threading.Event()
    release_lookup = threading.Event()

    async def scenario():
        bot = _make_runner(tmp_path, exchange, cancel_retry_base_s=0.05, cancel_retry_max_s=0.05)
        now = time.time()

        # Order A on T1: partially filled (2 of 4 filled, 2 resting), missing exchange_order_id
        cid_a = "sbe-lip-conc-a"
        exchange.resting["ex-a"] = {
            "client_order_id": cid_a, "ticker": "KXCONC-T1", "side": "ask", "count": "4.00", "exchange_index": 0
        }
        exchange.orders["ex-a"] = {**exchange.resting["ex-a"], "status": "resting", "filled": 2.0}
        bot.live_orders[cid_a] = _LiveOrder(cid_a, "", "lip", "KXCONC-T1", "no", 0.5, 4.0, 4.0, False, now, now + 900.0)
        bot.store.upsert_order(
            client_order_id=cid_a, exchange_order_id="", engine="lip", ticker="KXCONC-T1", side="no",
            price=0.5, contracts=4.0, closing=False, status="unanswered", placed_ts=now, expires_ts=now + 900.0,
        )
        bot._may_have_filled(bot.live_orders[cid_a], 4.0)

        # Order B on T2: disjoint resting order, missing exchange_order_id
        cid_b = "sbe-lip-conc-b"
        exchange.resting["ex-b"] = {
            "client_order_id": cid_b, "ticker": "KXCONC-T2", "side": "ask", "count": "4.00", "exchange_index": 0
        }
        exchange.orders["ex-b"] = {**exchange.resting["ex-b"], "status": "resting", "filled": 0.0}
        bot.live_orders[cid_b] = _LiveOrder(cid_b, "", "lip", "KXCONC-T2", "no", 0.5, 4.0, 4.0, False, now, now + 900.0)
        bot.store.upsert_order(
            client_order_id=cid_b, exchange_order_id="", engine="lip", ticker="KXCONC-T2", side="no",
            price=0.5, contracts=4.0, closing=False, status="unanswered", placed_ts=now, expires_ts=now + 900.0,
        )
        bot._may_have_filled(bot.live_orders[cid_b], 4.0)
        bot.store.commit()

        real_query = bot._query_orders_sync

        def gated_lookup(orders):
            if any(o.ticker == "KXCONC-T1" for o in orders):
                lookup_started.set()
                release_lookup.wait(5)
            return real_query(orders, stop_on_shutdown=False)

        bot._look_up_orders_sync = gated_lookup

        # Start worker lookup on A, then concurrently run single-shot shutdown_own_orders covering both A and B.
        worker_task = asyncio.create_task(bot._resolve_and_cancel_without_id([bot.live_orders[cid_a]], {cid_a: "queue_drained"}))
        await _until(lookup_started.is_set)
        shutdown_task = asyncio.create_task(bot._cancel_tracked_orders_once())
        await asyncio.sleep(0.02)
        release_lookup.set()
        done_shutdown, _ = await asyncio.gather(shutdown_task, worker_task)

        row_a = _order_row(bot.store.path, cid_a)
        row_b = _order_row(bot.store.path, cid_b)
        live_left = dict(bot.live_orders)
        bot.store.close()
        return done_shutdown, row_a, row_b, live_left

    done_shutdown, row_a, row_b, live_left = asyncio.run(scenario())
    assert done_shutdown is True
    assert exchange.resting == {}
    assert live_left == {}
    assert row_a == ("unanswered", "ex-a")
    assert row_b == ("cancelled", "ex-b")


def test_hung_lookup_on_one_ticker_does_not_starve_other_tickers(tmp_path, monkeypatch):
    """Per-ticker _cancel_lookups lets healthy tickers resolve & cancel immediately even when another ticker hangs."""
    monkeypatch.setattr(sbe_demo, "MAX_LOOKUP_WAIT_S", 0.08)
    exchange = StrictKalshiExchange()
    release_hung = threading.Event()

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        now = time.time()

        for cid, oid, ticker in (
            ("sbe-lip-hung-1", "ex-h1", "KXHUNG-T1"),
            ("sbe-lip-ok-2", "ex-ok2", "KXOK-T2"),
        ):
            exchange.resting[oid] = {
                "client_order_id": cid, "ticker": ticker, "side": "ask", "count": "4.00", "exchange_index": 0
            }
            exchange.orders[oid] = {**exchange.resting[oid], "status": "resting", "filled": 0.0}
            bot.live_orders[cid] = _LiveOrder(cid, "", "lip", ticker, "no", 0.5, 4.0, 4.0, False, now, now + 900.0)
            bot.store.upsert_order(
                client_order_id=cid, exchange_order_id="", engine="lip", ticker=ticker, side="no",
                price=0.5, contracts=4.0, closing=False, status="unanswered", placed_ts=now, expires_ts=now + 900.0,
            )
        bot.store.commit()

        real_query = bot._query_orders_sync

        def hanging_lookup(orders):
            if any(o.ticker == "KXHUNG-T1" for o in orders):
                release_hung.wait(10)
            return real_query(orders, stop_on_shutdown=False)

        bot._look_up_orders_sync = hanging_lookup

        first_done = await bot._cancel_tracked_orders_once()
        after_first_live = set(bot.live_orders)
        after_first_resting = set(exchange.resting)
        timeout_errs = events(bot, "order_lookup_error")

        # Add a third resting missing-ID order on KXOK-T3 while KXHUNG-T1 is STILL hung; it must cancel fast.
        cid3 = "sbe-lip-ok-3"
        exchange.resting["ex-ok3"] = {
            "client_order_id": cid3, "ticker": "KXOK-T3", "side": "ask", "count": "4.00", "exchange_index": 0
        }
        exchange.orders["ex-ok3"] = {**exchange.resting["ex-ok3"], "status": "resting", "filled": 0.0}
        bot.live_orders[cid3] = _LiveOrder(cid3, "", "lip", "KXOK-T3", "no", 0.5, 4.0, 4.0, False, now, now + 900.0)
        bot.store.upsert_order(
            client_order_id=cid3, exchange_order_id="", engine="lip", ticker="KXOK-T3", side="no",
            price=0.5, contracts=4.0, closing=False, status="unanswered", placed_ts=now, expires_ts=now + 900.0,
        )
        bot.store.commit()

        t0 = time.monotonic()
        second_done = await bot._cancel_tracked_orders_once()
        second_elapsed = time.monotonic() - t0
        after_second_live = set(bot.live_orders)
        after_second_resting = set(exchange.resting)
        release_hung.set()
        bot.store.close()
        return (
            first_done, after_first_live, after_first_resting, timeout_errs,
            second_done, second_elapsed, after_second_live, after_second_resting,
        )

    try:
        (
            first_done, after_first_live, after_first_resting, timeout_errs,
            second_done, second_elapsed, after_second_live, after_second_resting,
        ) = asyncio.run(scenario())
    finally:
        release_hung.set()

    assert first_done is False
    assert after_first_live == {"sbe-lip-hung-1"}
    assert after_first_resting == {"ex-h1"}
    assert len(timeout_errs) == 1
    assert second_done is False
    assert second_elapsed < 0.06
    assert after_second_live == {"sbe-lip-hung-1"}
    assert after_second_resting == {"ex-h1"}


def test_worker_missing_id_partial_fill_persists_unanswered_and_never_blocks_known_cancels(tmp_path):
    """Missing-ID lookup in _cancel_worker_loop runs off the hot loop and preserves 'unanswered' on partial fill."""
    exchange = StrictKalshiExchange()
    lookup_entered = threading.Event()
    release_lookup = threading.Event()

    async def scenario():
        bot = _make_runner(tmp_path, exchange, cancel_retry_base_s=0.02, cancel_retry_max_s=0.05)
        now = time.time()

        # Missing-ID order with 4 of 10 already filled, 6 resting
        cid_miss = "sbe-lip-pf-miss"
        exchange.resting["ex-pf"] = {
            "client_order_id": cid_miss, "ticker": "KXPF-T1", "side": "ask", "count": "10.00", "exchange_index": 0
        }
        exchange.orders["ex-pf"] = {**exchange.resting["ex-pf"], "status": "resting", "filled": 4.0}
        bot.live_orders[cid_miss] = _LiveOrder(cid_miss, "", "lip", "KXPF-T1", "no", 0.5, 10.0, 10.0, False, now, now + 900.0)
        bot.store.upsert_order(
            client_order_id=cid_miss, exchange_order_id="", engine="lip", ticker="KXPF-T1", side="no",
            price=0.5, contracts=10.0, closing=False, status="unanswered", placed_ts=now, expires_ts=now + 900.0,
        )
        bot.store.commit()

        # Urgent known order to cancel while missing-ID lookup is blocked
        (cid_known,) = _add_resting(bot, exchange, 1)

        real_query = bot._query_orders_sync

        def slow_lookup(orders):
            lookup_entered.set()
            release_lookup.wait(5)
            return real_query(orders, stop_on_shutdown=False)

        bot._look_up_orders_sync = slow_lookup

        stop = asyncio.Event()
        worker = asyncio.create_task(bot._cancel_worker_loop(stop))
        try:
            bot._enqueue_cancel(cid_miss, "queue_drained")
            await _until(lookup_entered.is_set)

            # Enqueue urgent known cancel while missing-ID lookup is still blocked
            bot._enqueue_cancel(cid_known, "delta_cancel")
            await _until(lambda: cid_known not in bot.live_orders)
            known_cancelled_while_blocked = "seed-0" not in exchange.resting and cid_miss in bot.live_orders

            release_lookup.set()
            await _until(lambda: cid_miss not in bot.live_orders)
        finally:
            release_lookup.set()
            stop.set()
            await worker

        miss_row = _order_row(bot.store.path, cid_miss)
        awaited = cid_miss in bot._fills_awaited
        bot.store.close()
        return known_cancelled_while_blocked, miss_row, awaited

    known_cancelled_while_blocked, miss_row, awaited = asyncio.run(scenario())
    assert known_cancelled_while_blocked is True
    assert exchange.resting == {}
    assert miss_row == ("unanswered", "ex-pf")
    assert awaited is True


def test_worker_hydrates_shard2_exchange_index_for_single_cancel(tmp_path):
    """Shard-2 missing-ID order hydrated from GET /portfolio/orders sends market_ticker on single DELETE."""
    exchange = StrictKalshiExchange()

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        now = time.time()
        cid = "sbe-cry-s2-missing"
        exchange.resting["ex-s2"] = {
            "client_order_id": cid, "ticker": "KXSHARD2-T1", "side": "ask", "count": "4.00", "exchange_index": 2
        }
        exchange.orders["ex-s2"] = {**exchange.resting["ex-s2"], "status": "resting", "filled": 0.0}
        # exchange_index starts as 0 (as loaded from ledger) and must be hydrated to 2 from lookup
        bot.live_orders[cid] = _LiveOrder(cid, "", "cry", "KXSHARD2-T1", "no", 0.5, 4.0, 4.0, False, now, now + 900.0, exchange_index=0)
        bot.store.upsert_order(
            client_order_id=cid, exchange_order_id="", engine="cry", ticker="KXSHARD2-T1", side="no",
            price=0.5, contracts=4.0, closing=False, status="unanswered", placed_ts=now, expires_ts=now + 900.0,
        )
        bot.store.commit()

        stop = asyncio.Event()
        worker = asyncio.create_task(bot._cancel_worker_loop(stop))
        try:
            bot._enqueue_cancel(cid, "delta_cancel")
            await _until(lambda: cid not in bot.live_orders)
        finally:
            stop.set()
            await worker

        row = _order_row(bot.store.path, cid)
        bot.store.close()
        return row

    row = asyncio.run(scenario())
    assert exchange.resting == {}
    assert row == ("cancelled", "ex-s2")


def test_worker_unattributed_batch_cancel_error_keeps_unconfirmed_order_open_and_retries(tmp_path):
    """_send_worker_cancels keeps unconfirmed orders open and retries when batch response has empty order_id error."""
    exchange = StrictKalshiExchange()
    calls = 0

    def fail_once(orders):
        nonlocal calls
        calls += 1
        if calls == 1:
            exchange.resting.pop(orders[0]["order_id"], None)
            return httpx.Response(
                200,
                json={
                    "orders": [
                        {"order_id": orders[0]["order_id"], "reduced_by": "2.00"},
                        {"order_id": "", "error": {"code": "service_unavailable"}},
                    ]
                },
            )
        return None

    exchange.cancel_override = fail_once

    async def scenario():
        bot = _make_runner(tmp_path, exchange, cancel_retry_base_s=0.02, cancel_retry_max_s=0.05)
        cid_ok, cid_bad = _add_resting(bot, exchange, 2)
        stop = asyncio.Event()
        worker = asyncio.create_task(bot._cancel_worker_loop(stop))
        try:
            bot._enqueue_cancel(cid_ok, "queue_drained")
            bot._enqueue_cancel(cid_bad, "queue_drained")
            await _until(lambda: cid_ok not in bot.live_orders and cid_bad not in bot.live_orders)
        finally:
            stop.set()
            await worker
        ok_status, _ = _order_row(bot.store.path, cid_ok)
        bad_status, _ = _order_row(bot.store.path, cid_bad)
        bot.store.close()
        return ok_status, bad_status

    ok_status, bad_status = asyncio.run(scenario())
    assert calls >= 2
    assert exchange.resting == {}
    assert ok_status == "cancelled"
    assert bad_status == "cancelled"


def test_halt_batch_cancel_registers_fills_awaited_when_marking_unanswered(tmp_path):
    """If _batch_cancel_known_orders marks a resolved order 'unanswered', it also registers _fills_awaited in memory."""
    exchange = StrictKalshiExchange()
    exchange.groups_work = False

    async def scenario():
        bot = _make_runner(tmp_path, exchange)
        now = time.time()
        cid = "sbe-lip-halt-pf"
        exchange.resting["ex-hpf"] = {
            "client_order_id": cid, "ticker": "KXHALT-T1", "side": "ask", "count": "4.00", "exchange_index": 0
        }
        exchange.orders["ex-hpf"] = {**exchange.resting["ex-hpf"], "status": "resting", "filled": 2.0}
        # Not in _fills_awaited yet (simulates missing-ID resting order on halt-and-resume)
        bot.live_orders[cid] = _LiveOrder(cid, "", "lip", "KXHALT-T1", "no", 0.5, 4.0, 4.0, False, now, now + 900.0)
        bot.store.upsert_order(
            client_order_id=cid, exchange_order_id="", engine="lip", ticker="KXHALT-T1", side="no",
            price=0.5, contracts=4.0, closing=False, status="resting", placed_ts=now, expires_ts=now + 900.0,
        )
        bot.store.commit()

        done = await bot._cancel_tracked_orders_once()
        row = _order_row(bot.store.path, cid)
        awaited = cid in bot._fills_awaited
        awaited_contracts = bot._fills_awaited[cid].contracts if awaited else 0.0
        bot.store.close()
        return done, row, awaited, awaited_contracts

    done, row, awaited, awaited_contracts = asyncio.run(scenario())
    assert done is True
    assert exchange.resting == {}
    assert row == ("unanswered", "ex-hpf")
    assert awaited is True
    assert awaited_contracts == pytest.approx(2.0)
