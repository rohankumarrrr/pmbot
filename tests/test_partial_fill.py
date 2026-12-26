from __future__ import annotations

import asyncio
import contextlib

import pytest

from pmbot.kalshi import sbe
from pmbot.lp import Program
from test_graceful_stop import FakeExchange, _demo_runner
from test_sbe_shield import FakeDelta, make_book

TICKER = "KXFAKE-T1"
OTHERS_AHEAD = 60.0


async def fill_over_the_stream(runner, order, contracts):
    runner.handle_main_event(sbe.FillEvent(
        sid=1, seq=1, sending_ts_ms=0, request_id=None, exchange_index=0, event_ts_ms=1, yes_price=0.5,
        count=contracts, fee_cost=0.0, post_position=contracts, is_taker=False, side="bid", purchased_side="yes",
        action="buy", subaccount=0, trade_id="t-1", order_id=order.exchange_order_id, market_ticker=TICKER,
        client_order_id=order.client_order_id))


async def fill_found_by_the_reconcile(runner, order, contracts):
    fill = {"order_id": order.exchange_order_id, "fill_id": "f-1", "ticker": TICKER, "side": "yes",
            "count_fp": str(contracts), "yes_price_dollars": "0.5000"}
    runner._reconcile_sync = lambda _min_ts: ({order.client_order_id}, {}, {0: 500.0}, [fill], {TICKER: contracts})
    await runner._reconcile_once()


def others_add(runner, contracts):
    delta = sbe.OrderbookDelta(
        sid=1, seq=2, sending_ts_ms=0, request_id=None, clock=1, market_id="m", market_ticker=TICKER,
        price=0.5, delta=contracts, side="yes", updated_ts_ms=None)
    runner.books[TICKER].apply_delta(delta)
    runner.handle_main_event(delta)


@contextlib.asynccontextmanager
async def resting_quote(tmp_path, contracts):
    runner = _demo_runner(tmp_path, FakeExchange())
    runner.books = {TICKER: make_book([(0.5, OTHERS_AHEAD)], [(0.45, 300.0)], TICKER)}
    runner.shield.set_program(Program(TICKER, "KXFAKE", 100.0, 20.0, 0.5, 0.0, 4e9))
    runner._unwind_open_inventory = lambda _positions: asyncio.sleep(0)
    order = await runner._place_live_order(
        engine="lip", ticker=TICKER, side="yes", price=0.5, contracts=contracts, initial_queue_ahead=OTHERS_AHEAD)
    runner.books[TICKER].apply_delta(FakeDelta(TICKER, 0, 0.5, contracts, "yes"))
    yield runner, order
    runner.store.close()


def share_of(runner, order):
    return runner.shield.accrual.current_share(order.client_order_id)


@pytest.mark.parametrize("fill", [fill_over_the_stream, fill_found_by_the_reconcile])
def test_a_part_filled_quote_is_credited_for_what_still_rests(tmp_path, fill):
    async def scenario():
        async with resting_quote(tmp_path, 50) as (runner, order):
            runner.books[TICKER].apply_delta(FakeDelta(TICKER, 0, 0.5, -40, "yes"))
            await fill(runner, order, 40.0)
            assert order.remaining == 10
            assert share_of(runner, order) == pytest.approx(10 / (10 + OTHERS_AHEAD))

            others_add(runner, 30)
            assert share_of(runner, order) == pytest.approx(10 / (10 + OTHERS_AHEAD + 30))
    asyncio.run(scenario())


@pytest.mark.parametrize("fill", [fill_over_the_stream, fill_found_by_the_reconcile])
def test_a_part_fill_does_not_change_when_a_drained_queue_pulls_the_quote(tmp_path, fill):
    async def scenario():
        async with resting_quote(tmp_path, 50) as (runner, order):
            runner.books[TICKER].apply_delta(FakeDelta(TICKER, 0, 0.5, -20, "yes"))
            await fill(runner, order, 20.0)
            others_add(runner, -(OTHERS_AHEAD - 25 - 20))
            assert not runner._pending_cancel_cids
            others_add(runner, -1)
            assert runner._pending_cancel_cids == {order.client_order_id}
    asyncio.run(scenario())


@pytest.mark.parametrize("fill", [fill_over_the_stream, fill_found_by_the_reconcile])
def test_a_quote_being_cancelled_earns_nothing_more_when_part_of_it_fills(tmp_path, fill):
    async def scenario():
        async with resting_quote(tmp_path, 50) as (runner, order):
            others_add(runner, -(OTHERS_AHEAD - 20))
            assert runner._pending_cancel_cids == {order.client_order_id}
            await fill(runner, order, 40.0)
            assert share_of(runner, order) == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("fill", [fill_over_the_stream, fill_found_by_the_reconcile])
def test_a_fully_filled_quote_leaves_the_shield(tmp_path, fill):
    async def scenario():
        async with resting_quote(tmp_path, 50) as (runner, order):
            await fill(runner, order, 50.0)
            assert not runner.live_orders and runner.shield.active_quotes() == []
    asyncio.run(scenario())
