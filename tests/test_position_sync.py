from __future__ import annotations

import asyncio

import pytest

from pmbot.kalshi import sbe
from pmbot.sbe_demo import MAY_STILL_BOOK_S
from test_graceful_stop import FakeExchange, _demo_runner

TICKER = "KXFAKE-T1"


def fill(runner, order):
    yes = order.side == "yes"
    runner.handle_main_event(sbe.FillEvent(
        sid=1, seq=1, sending_ts_ms=0, request_id=None, exchange_index=0, event_ts_ms=1,
        yes_price=order.price if yes else 1.0 - order.price, count=order.contracts, fee_cost=0.0,
        post_position=order.contracts, is_taker=False, side="bid" if yes else "ask", purchased_side=order.side,
        action="buy", subaccount=0, trade_id="t-1", order_id=order.exchange_order_id, market_ticker=TICKER,
        client_order_id=order.client_order_id))


def positions_read(runner, positions, during=lambda: None):
    loop = asyncio.get_running_loop()

    def read(_min_ts):
        async def on_the_loop():
            during()
        asyncio.run_coroutine_threadsafe(on_the_loop(), loop).result(5)
        return set(), {}, {0: 500.0}, [], positions

    runner._reconcile_sync = read


@pytest.mark.parametrize("side, held", [("yes", 20.0), ("no", -20.0)])
def test_a_fill_that_lands_while_positions_are_read_stays_on_record(tmp_path, side, held):
    async def scenario():
        runner = _demo_runner(tmp_path, FakeExchange())
        order = await runner._place_live_order(engine="lip", ticker=TICKER, side=side, price=0.5, contracts=20)

        positions_read(runner, {}, during=lambda: fill(runner, order))
        await runner._reconcile_once()
        assert runner.net_positions[TICKER] == held
        assert runner._total_open_inventory_cost() == 10.0

        positions_read(runner, {TICKER: held})
        await runner._reconcile_once()
        assert runner.net_positions[TICKER] == held

        runner._last_fill_recorded_at[TICKER] -= MAY_STILL_BOOK_S + 1
        positions_read(runner, {})
        await runner._reconcile_once()
        assert runner.net_positions[TICKER] == 0.0
        assert runner._total_open_inventory_cost() == 0.0
        runner.store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("seconds_before_the_read, kept", [(1, True), (MAY_STILL_BOOK_S - 1, True), (MAY_STILL_BOOK_S + 1, False)])
def test_a_positions_answer_that_may_lag_a_fill_does_not_clear_it(tmp_path, seconds_before_the_read, kept):
    async def scenario():
        runner = _demo_runner(tmp_path, FakeExchange())
        order = await runner._place_live_order(engine="lip", ticker=TICKER, side="yes", price=0.5, contracts=20)
        fill(runner, order)
        runner._last_fill_recorded_at[TICKER] -= seconds_before_the_read
        positions_read(runner, {})
        await runner._reconcile_once()
        assert runner.net_positions[TICKER] == (20.0 if kept else 0.0)
        runner.store.close()

    asyncio.run(scenario())
