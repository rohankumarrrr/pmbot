from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest

from pmbot import sbe_demo
from pmbot.kalshi import sbe
from pmbot.sbe_demo import MAY_STILL_BOOK_S
from test_crypto_limits import STRIKES, Crypto, crypto
from test_graceful_stop import _demo_runner, FakeExchange
from test_position_sync import TICKER, fill, positions_read

OFFLINE = SimpleNamespace(connected=False)


def run(coroutine):
    async def limited():
        async with asyncio.timeout(20):
            return await coroutine
    return asyncio.run(limited())


def resting_usd(bot: Crypto) -> float:
    def cost(order):
        price = float(order["price"])
        return float(order["count"]) * (price if order["side"] == "bid" else 1.0 - price)
    return round(sum(map(cost, bot.exchange.resting.values())), 2)


def fills_unannounced(bot: Crypto, order) -> None:
    bot.exchange.resting.pop(order.exchange_order_id)
    bot.positions[order.ticker] = order.contracts
    bot.value += order.price * order.contracts
    bot.cash -= order.price * order.contracts


def order_update(order, status: str, filled: float) -> sbe.UserOrderEvent:
    return sbe.UserOrderEvent(
        sid=1, seq=1, sending_ts_ms=0, request_id=None, order_id=order.exchange_order_id, user_id="u", exchange_index=2,
        status=status, side="bid", outcome_side="yes", yes_price=order.price, fill_count=filled,
        remaining_count=order.contracts - filled, initial_count=order.contracts, taker_fill_cost=0.0,
        maker_fill_cost=order.price * filled, taker_fees=0.0, maker_fees=0.0, self_trade_prevention_type=None,
        last_update_reason=None, created_ts_ms=1, last_updated_ts_ms=1, expiration_ts_ms=None, subaccount=0,
        market_ticker=order.ticker, client_order_id=order.client_order_id, order_group_id="")


async def cancel(bot: Crypto, *orders) -> None:
    for order in orders:
        bot.runner._enqueue_cancel(order.client_order_id, "delta_cancel")
    stop = asyncio.Event()
    worker = asyncio.create_task(bot.runner._cancel_worker_loop(stop))
    while any(order.client_order_id in bot.runner.live_orders for order in orders):
        await asyncio.sleep(0.005)
    stop.set()
    await worker


async def cancelled_one_by_one(bot, orders):
    for order in orders:
        await cancel(bot, order)


async def cancelled_together(bot, orders):
    await cancel(bot, *orders)


async def reported_executed(bot, orders):
    for order in orders:
        bot.runner.handle_main_event(order_update(order, "executed", order.contracts))


async def missing_from_the_next_reconcile(bot, orders):
    lagging = {}, 0.0
    for order in orders:
        order.placed_ts -= 30
    bot.positions, bot.value, now = *lagging, (bot.positions, bot.value)
    bot.seconds_later(60)
    bot.runner._reconcile_sync = lambda _t: (set(), {}, {0: 1000.0, 2: 100.0}, [], {})
    bot.runner._exchange_portfolio_value_usd = 0.0
    await bot.reconcile()
    bot.positions, bot.value = now


@pytest.mark.parametrize("leaves", [
    cancelled_one_by_one, cancelled_together, reported_executed, missing_from_the_next_reconcile])
def test_an_order_that_filled_unnoticed_is_not_placed_again(crypto, leaves):
    bot = crypto(cash=100.0, bankroll=60.0)

    async def scenario():
        placed = await bot.passes(1)
        orders = list(bot.runner.live_orders.values())
        for order in orders:
            fills_unannounced(bot, order)
        await leaves(bot, orders)
        assert not bot.runner.live_orders
        between_reads = await bot.one_pass()
        bot.runner._reconcile_sync = bot.read
        return placed, between_reads, await bot.passes(1)

    assert run(scenario()) == (STRIKES[:2], [], [])


@pytest.mark.parametrize("filled_first, next_pass", [(0.0, STRIKES[:3]), (20.0, [])])
def test_only_a_cancel_that_shows_an_unrecorded_fill_makes_crypto_wait(crypto, filled_first, next_pass):
    bot = crypto(cash=100.0)

    async def scenario():
        await bot.passes(1)
        orders = list(bot.runner.live_orders.values())
        on_exchange = bot.exchange.resting[orders[0].exchange_order_id]
        on_exchange["count"] = f"{orders[0].contracts - filled_first:.2f}"
        await cancel(bot, orders[0])
        await cancel(bot, *orders[1:])
        return await bot.one_pass()

    assert run(scenario()) == next_pass


@pytest.mark.parametrize("status, filled, next_pass", [
    ("canceled", 0.0, STRIKES[:3]), ("expired", 0.0, STRIKES[:3]), ("canceled", 20.0, []), ("executed", 50.0, [])])
def test_only_an_order_update_that_shows_an_unrecorded_fill_makes_crypto_wait(crypto, status, filled, next_pass):
    bot = crypto(cash=100.0)

    async def scenario():
        await bot.passes(1)
        for order in list(bot.runner.live_orders.values()):
            bot.runner.handle_main_event(order_update(order, status, filled))
        return await bot.one_pass()

    assert run(scenario()) == next_pass


@pytest.mark.parametrize("limits, at_most", [(dict(bankroll=60.0), 50.0), (dict(cash=100.0, reserve=20.0), 75.0)])
@pytest.mark.parametrize("lost", [1, 2, 99])
def test_an_order_the_exchange_booked_but_never_answered_uses_up_room(crypto, limits, at_most, lost):
    bot = crypto(**limits)
    answers = []

    async def answer():
        answers.append(1)
        if len(answers) >= lost:
            raise httpx.ReadTimeout("no answer")
        return httpx.Response(201, json={"order": {"order_id": f"ex-{len(bot.exchange.placed)}", "status": "resting"}})

    bot.exchange.after_accept = answer

    async def scenario():
        await bot.passes(1)
        await bot.one_pass()

    run(scenario())
    assert resting_usd(bot) <= at_most
    assert len(bot.exchange.placed) == min(lost, 2 if "bankroll" in limits else 3)


def test_a_crypto_fill_in_the_middle_of_a_pass_ends_the_pass(crypto):
    bot = crypto()

    async def first_order_fills_while_the_second_is_sent():
        if len(bot.exchange.placed) == 2:
            bot.fill(next(iter(bot.runner.live_orders.values())))

    bot.exchange.before_accept = first_order_fills_while_the_second_is_sent
    run(bot.passes(1))
    assert [order["ticker"] for order in bot.exchange.placed] == STRIKES[:2]


def test_an_order_still_on_its_way_uses_up_room(crypto):
    bot = crypto(bankroll=100.0)

    async def scenario():
        bot.seconds_later(60)
        await bot.reconcile()
        go, sent = asyncio.Event(), asyncio.Event()

        async def hold_the_reward_order():
            if bot.exchange.placed[-1]["ticker"] == TICKER:
                sent.set()
                await go.wait()

        bot.exchange.before_accept = hold_the_reward_order
        reward = asyncio.create_task(
            bot.runner._place_live_order(engine="lip", ticker=TICKER, side="no", price=0.5, contracts=80))
        await sent.wait()
        crypto_orders = await bot.one_pass()
        go.set()
        assert await reward is not None
        return crypto_orders

    assert run(scenario()) == STRIKES[:2]
    assert resting_usd(bot) == 90.0


@pytest.mark.parametrize("engines", [("cry", "wth"), ("cry", "lip"), ("lip", "wth")])
def test_two_engines_placing_at_the_same_moment_share_one_bankroll(crypto, monkeypatch, engines):
    bot = crypto(bankroll=50.0)
    runner, together = bot.runner, threading.Barrier(2, timeout=10)
    runner.cfg.weather_refresh_s = runner.cfg.lp_refresh_s = 0.0
    runner.cfg.weather_max_quotes = runner.cfg.max_lp_quotes = 100
    stops = {engine: asyncio.Event() for engine in engines}

    def scan(engine, found):
        def answer(*_args, **_kwargs):
            stops[engine].set()
            together.wait()
            return found
        return answer

    async def a_round_trip():
        await asyncio.sleep(0.01)

    bot.exchange.before_accept = a_round_trip
    monkeypatch.setattr(sbe_demo.crypto_pricer, "scan_live_crypto", scan("cry", bot.surfaces))
    monkeypatch.setattr(sbe_demo.weather_anchor, "scan_live_weather", scan("wth", []))
    monkeypatch.setattr(sbe_demo, "select_weather_execution_candidates", lambda *_a, **_k: [
        (SimpleNamespace(ticker=f"KXHIGHNY-D{i}-T1", event_ticker=f"KXHIGHNY-D{i}"), "yes", 0.50, 0.05) for i in range(4)])
    runner._select_demo_lip_candidates_sync = scan("lip", [(f"KXLIP{i}-T1", "no", 0.50, 50.0, 0.9) for i in range(4)])
    runner._refresh_balances_sync = lambda: {0: 1000.0, 2: 1000.0}
    loops = {"cry": runner._crypto_loop, "wth": runner._weather_loop, "lip": runner._lp_refresh_loop}

    async def scenario():
        bot.seconds_later(60)
        await bot.reconcile()
        await asyncio.gather(*(loops[engine](OFFLINE, stops[engine]) for engine in engines))

    run(scenario())
    assert resting_usd(bot) == 50.0


def test_an_empty_answer_while_positions_are_worth_something_keeps_the_record(crypto):
    bot = crypto(bankroll=80.0)
    bot.holds(TICKER, -100.0, on_record=-100.0)
    bot.runner._fetch_market_mids_sync = lambda _tickers: {}

    async def scenario():
        good, bot.positions = bot.positions, {}
        waited = await bot.passes(2)
        kept = bot.runner._total_open_inventory_cost()
        bot.positions = good
        after = await bot.passes(1)
        bot.positions, bot.value = {}, 0.0
        bot.runner.live_orders.clear()
        settled = await bot.passes(2)
        return waited, kept, after, settled

    assert run(scenario()) == ([], 50.0, STRIKES[:1], STRIKES[:3])


def test_a_late_balance_answer_does_not_replace_a_newer_one(crypto):
    bot = crypto(cash=100.0, reserve=20.0)
    began, release = threading.Event(), threading.Event()

    def slow_balance():
        cash = bot.cash
        began.set()
        release.wait(10)
        return {0: 0.0, 2: cash}

    bot.runner._refresh_balances_sync = slow_balance

    async def scenario():
        stop = asyncio.Event()
        reward = asyncio.create_task(bot.runner._lp_refresh_loop(OFFLINE, stop))
        while not began.is_set():
            await asyncio.sleep(0.005)
        first = await bot.passes(1, fills=True)
        after_the_fill = await bot.passes(1)
        release.set()
        stop.set()
        await reward
        return first, after_the_fill, await bot.one_pass()

    assert run(scenario()) == (STRIKES[:3], [], [])


@pytest.mark.parametrize("seconds_ago, kept", [(1, True), (MAY_STILL_BOOK_S + 1, False)])
def test_a_fill_from_seconds_before_a_restart_stays_on_record(tmp_path, seconds_ago, kept):
    async def scenario():
        before = _demo_runner(tmp_path, FakeExchange())
        order = await before._place_live_order(engine="lip", ticker=TICKER, side="yes", price=0.5, contracts=20)
        fill(before, order)
        before.store.con.execute("UPDATE sbe_demo_fills SET fill_ts = fill_ts - ?", [seconds_ago])
        before.store.commit()
        before.store.close()

        after = _demo_runner(tmp_path, FakeExchange())
        assert after.net_positions[TICKER] == 20.0
        positions_read(after, {})
        await after._reconcile_once()
        held = after.net_positions[TICKER], after._total_open_inventory_cost()
        after.store.close()
        return held

    assert run(scenario()) == ((20.0, 10.0) if kept else (0.0, 0.0))


def test_after_a_restart_crypto_waits_for_a_read_that_cannot_miss_an_earlier_fill(crypto):
    before = crypto(bankroll=60.0)
    assert before.quotes(1, fills=True) == STRIKES[:2]
    after = crypto(bankroll=60.0)

    async def scenario():
        after.positions, after.value = {TICKER: 10.0}, 5.0
        await after.reconcile()
        too_soon = await after.one_pass()
        after.positions, after.value = {**before.positions, TICKER: 10.0}, 55.0
        return too_soon, await after.passes(2)

    assert run(scenario()) == ([], [])
