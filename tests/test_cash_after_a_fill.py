from __future__ import annotations

import asyncio
import time

import pytest

from pmbot.kalshi import sbe
from pmbot.sbe_demo import MAY_STILL_BOOK_S
from test_graceful_stop import FakeExchange, _demo_runner

CASH, RESERVE, ORDER = 100.0, 20.0, 25.0


def start(tmp_path):
    runner = _demo_runner(tmp_path, FakeExchange())
    runner.cfg.bankroll_usd, runner.cfg.min_free_cash_usd = 1000.0, RESERVE
    runner._unwind_open_inventory = lambda _positions: asyncio.sleep(0)
    return runner


@pytest.fixture
def bot(tmp_path):
    runner = start(tmp_path)
    read(runner, CASH, began_s_ago=60)
    yield runner
    runner.store.close()


async def gone_from_the_exchange(runner, order) -> None:
    await runner.executor.cancel_order(order.exchange_order_id)


def seconds_later(runner, seconds: float) -> None:
    runner._fills_maybe_not_in_balances = [(at - seconds, *fill) for at, *fill in runner._fills_maybe_not_in_balances]
    for awaited in runner._fills_awaited.values():
        awaited.since -= seconds
    runner._shard_balances_from -= seconds


def read(runner, cash: float, *, began_s_ago: float = 0.0, crypto_cash: float = CASH) -> None:
    runner._keep_balances({0: cash, 2: crypto_cash}, time.monotonic() - began_s_ago)


async def place(runner, name: str, *, engine: str = "lip", shard: int = 0, side: str = "no", closing: bool = False):
    return await runner._place_live_order(
        engine=engine, ticker=name, side=side, price=0.50, contracts=50, exchange_index=shard, closing=closing)


async def placed(runner, tries: int, **kwargs) -> int:
    return sum([await place(runner, f"KXNEW{time.monotonic_ns()}-T{i}", **kwargs) is not None for i in range(tries)])


def fill(runner, order, contracts: float = 50.0, fee: float = 0.0) -> None:
    runner.handle_main_event(sbe.FillEvent(
        sid=1, seq=1, sending_ts_ms=0, request_id=None, exchange_index=order.exchange_index, event_ts_ms=1,
        yes_price=order.price if order.side == "yes" else 1.0 - order.price, count=contracts, fee_cost=fee,
        post_position=contracts, is_taker=False, side="bid" if order.side == "yes" else "ask",
        purchased_side=order.side, action="buy", subaccount=0, trade_id=f"t-{time.monotonic_ns()}",
        order_id=order.exchange_order_id, market_ticker=order.ticker, client_order_id=order.client_order_id))


@pytest.mark.parametrize("engine", ["lip", "wth"])
@pytest.mark.parametrize("filled", [50.0, 40.0])
def test_a_fill_uses_up_cash_before_the_next_balance_read(bot, engine, filled):
    async def scenario():
        fill(bot, await place(bot, "KXFILLS-T1", engine=engine), filled)
        return await placed(bot, 5, engine=engine)

    assert asyncio.run(scenario()) == 2
    resting = sum(o.price * o.remaining for o in bot.live_orders.values())
    assert CASH - 0.50 * filled - resting >= RESERVE


@pytest.mark.parametrize("began_after_s, shows_the_fill, more_orders", [
    (1.0, False, 2), (MAY_STILL_BOOK_S - 1, False, 2), (MAY_STILL_BOOK_S - 1, True, 1), (MAY_STILL_BOOK_S + 1, True, 2)])
def test_a_balance_read_soon_after_a_fill_may_not_show_it(bot, began_after_s, shows_the_fill, more_orders):
    async def scenario():
        fill(bot, await place(bot, "KXFILLS-T1"))
        read(bot, CASH - ORDER if shows_the_fill else CASH, began_s_ago=-began_after_s)
        return await placed(bot, 5)

    assert asyncio.run(scenario()) == more_orders


def test_two_fills_before_a_read_both_count(bot):
    async def scenario():
        for name in ("KXFILLS-T1", "KXFILLS-T2"):
            fill(bot, await place(bot, name))
        return await placed(bot, 5)

    assert asyncio.run(scenario()) == 1


def test_a_fill_on_the_crypto_shard_leaves_the_other_shards_cash_alone(bot):
    async def scenario():
        fill(bot, await place(bot, "KXBTCD-T1", engine="cry", shard=2, side="yes"))
        return await placed(bot, 5), await placed(bot, 5, engine="cry", shard=2)

    assert asyncio.run(scenario()) == (3, 2)


def test_a_fill_that_closes_a_position_costs_no_cash(bot):
    async def scenario():
        fill(bot, await place(bot, "KXFILLS-T1"))
        seconds_later(bot, 60)
        read(bot, CASH - ORDER)
        fill(bot, await place(bot, "KXFILLS-T1", side="yes", closing=True))
        return await placed(bot, 5)

    assert asyncio.run(scenario()) == 2


def test_only_the_part_of_a_fill_past_the_position_costs_cash(bot):
    bot._record_fill_inventory("KXFILLS-T1", "no", 0.50, 20.0, seconds_ago=60)
    read(bot, CASH)
    bot._record_fill_inventory("KXFILLS-T1", "yes", 0.50, 50.0)
    assert bot._room(0) == CASH - RESERVE - 0.50 * 30.0


def test_a_fill_stays_counted_for_as_long_as_balance_reads_fail(bot):
    def fails(*_args):
        raise RuntimeError("no answer")

    async def scenario():
        fill(bot, await place(bot, "KXFILLS-T1"))
        seconds_later(bot, 86400)
        bot._reconcile_sync = bot._refresh_balances_sync = fails
        bot.cfg.lp_refresh_s = 0.0
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await bot._reconcile_once()
        stop = asyncio.Event()
        rewards = asyncio.create_task(bot._lp_refresh_loop(None, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await rewards
        still_counted = await placed(bot, 5)
        read(bot, CASH - ORDER)
        return still_counted, await placed(bot, 5)

    assert asyncio.run(scenario()) == (2, 0)


def rest_fill(order, **kwargs) -> dict:
    return {"order_id": order.exchange_order_id, "fill_id": "f1", "ticker": order.ticker, "side": "no",
            "count_fp": "50", "no_price_dollars": "0.50", "ts": time.time(), **kwargs}


@pytest.mark.parametrize("seen_by", ["stream", "reconcile", "restart"])
def test_the_fee_of_a_fill_is_counted_too(bot, tmp_path, seen_by):
    async def scenario():
        order = await place(bot, "KXFILLS-T1")
        if seen_by == "reconcile":
            await gone_from_the_exchange(bot, order)
            await reconcile(bot, CASH, [rest_fill(order, fee_cost="0.44")])
        else:
            fill(bot, order, fee=0.44)
        if seen_by != "restart":
            return bot._room(0)
        restarted = start(tmp_path)
        try:
            read(restarted, CASH)
            return restarted._room(0)
        finally:
            restarted.store.close()

    assert asyncio.run(scenario()) == pytest.approx(CASH - ORDER - 0.44 - RESERVE)


@pytest.mark.parametrize("closing, more_orders", [(False, 2), (True, 3)])
def test_a_restart_seconds_after_a_fill_still_counts_it(bot, tmp_path, closing, more_orders):
    async def scenario():
        fill(bot, await place(bot, "KXFILLS-T1", closing=closing))
        restarted = start(tmp_path)
        try:
            read(restarted, CASH)
            return await placed(restarted, 5)
        finally:
            restarted.store.close()

    assert asyncio.run(scenario()) == more_orders


def order_update(order, status: str, filled: float) -> sbe.UserOrderEvent:
    return sbe.UserOrderEvent(
        sid=1, seq=1, sending_ts_ms=0, request_id=None, order_id=order.exchange_order_id, user_id="u",
        exchange_index=0, status=status, side="ask", outcome_side="no", yes_price=0.5, fill_count=filled,
        remaining_count=0.0, initial_count=order.contracts, taker_fill_cost=0.0, maker_fill_cost=0.0, taker_fees=0.0,
        maker_fees=0.0, self_trade_prevention_type=None, last_update_reason=None, created_ts_ms=1,
        last_updated_ts_ms=1, expiration_ts_ms=None, subaccount=0, market_ticker=order.ticker,
        client_order_id=order.client_order_id, order_group_id="")


async def reported_executed(bot, order):
    bot.handle_main_event(order_update(order, "executed", 50.0))


async def found_gone_by_its_cancel(bot, order):
    bot._enqueue_cancel(order.client_order_id, "sweep")
    stop = asyncio.Event()
    worker = asyncio.create_task(bot._cancel_worker_loop(stop))
    async with asyncio.timeout(10):
        while order.client_order_id in bot.live_orders:
            await asyncio.sleep(0.005)
        stop.set()
        await worker


async def missing_from_a_reconcile_that_lags(bot, order):
    order.placed_ts -= 30
    await reconcile(bot, CASH)


async def reconcile(bot, cash: float, fills: list | None = None) -> None:
    bot._reconcile_sync = lambda _since: (set(bot.live_orders), {}, {0: cash, 2: CASH}, fills or [], {})
    await bot._reconcile_once()


@pytest.mark.parametrize("leaves", [reported_executed, found_gone_by_its_cancel, missing_from_a_reconcile_that_lags])
@pytest.mark.parametrize("limits", [dict(), dict(bankroll_usd=80.0, min_free_cash_usd=0.0)])
def test_an_order_that_left_the_books_filled_counts_before_its_fill_arrives(bot, leaves, limits):
    for name, value in limits.items():
        setattr(bot.cfg, name, value)

    async def scenario():
        order = await place(bot, "KXFILLS-T1")
        await gone_from_the_exchange(bot, order)
        await leaves(bot, order)
        before_it_arrives = await placed(bot, 5)
        fill(bot, order)
        return before_it_arrives, bot._fills_awaited, await placed(bot, 5)

    assert asyncio.run(scenario()) == (2, {}, 0)


@pytest.mark.parametrize("updated, more_orders", [(("canceled", 0.0), 3), (("expired", 0.0), 3), (("canceled", 40.0), 2)])
def test_only_the_unrecorded_part_of_an_order_update_counts(bot, updated, more_orders):
    async def scenario():
        bot.handle_main_event(order_update(await place(bot, "KXFILLS-T1"), *updated))
        return await placed(bot, 5)

    assert asyncio.run(scenario()) == more_orders


def test_an_order_that_got_no_answer_counts_until_a_later_reconcile_settles_it(bot, monkeypatch):
    async def lost(_request):
        raise TimeoutError

    async def scenario():
        with monkeypatch.context() as patched:
            patched.setattr(bot.executor, "create_order", lost)
            assert await place(bot, "KXFILLS-T1") is None
        room = [bot._room(0)]
        for wait_s in (1, MAY_STILL_BOOK_S):
            seconds_later(bot, wait_s)
            await reconcile(bot, CASH)
            room.append(bot._room(0))
        return room

    assert asyncio.run(scenario()) == [CASH - RESERVE - ORDER, CASH - RESERVE - ORDER, CASH - RESERVE]


def test_an_order_the_hourly_cap_held_back_does_not_count(bot):
    bot.executor.hourly_limiter.max_orders_per_hour = 1

    async def scenario():
        assert await place(bot, "KXFILLS-T1") is not None
        unsure_from = bot._holdings_unsure_from
        assert await placed(bot, 3) == 0
        return bot._room(0), bot._fills_awaited, bot._holdings_unsure_from == unsure_from

    assert asyncio.run(scenario()) == (CASH - RESERVE - ORDER, {}, True)


def test_an_old_fill_first_seen_in_a_reconcile_is_not_taken_off_twice(bot):
    async def scenario():
        order = await place(bot, "KXFILLS-T1")
        await gone_from_the_exchange(bot, order)
        await reconcile(bot, CASH - ORDER, [rest_fill(order, ts=time.time() - 3600)])
        return bot._room(0)

    assert asyncio.run(scenario()) == CASH - ORDER - RESERVE
