from __future__ import annotations

import asyncio
import sqlite3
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
