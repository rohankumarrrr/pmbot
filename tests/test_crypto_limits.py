from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from pmbot import sbe_demo
from pmbot.kalshi import sbe
from pmbot.kalshi.client import KalshiError
from test_graceful_stop import FakeExchange, _demo_runner

INDEX = "BRTI"
STRIKES = [f"KXBTCD-{i}" for i in range(20)]
A_QUOTE = 25.0
OTHER_SHARD_CASH = 1000.0


class Crypto:
    def __init__(self, tmp_path, monkeypatch, strikes=STRIKES, *, cash=1000.0, bankroll=1000.0, reserve=20.0):
        self.cash, self.positions, self.value, self.fails = cash, {}, 0.0, False
        self.exchange = FakeExchange()
        self.runner = runner = _demo_runner(
            tmp_path, self.exchange, crypto_refresh_s=0.0, crypto_max_quotes=100, max_quote_usd=A_QUOTE, contracts_per_side=50)
        runner.cfg.bankroll_usd, runner.cfg.min_free_cash_usd = bankroll, reserve
        runner.cf_buffers = {INDEX: SimpleNamespace(latest=lambda: None)}
        runner._fee_guard_ok = True
        runner._shard_balances = {0: OTHER_SHARD_CASH, 2: cash}
        runner._reconcile_sync = self.read
        surfaces = [SimpleNamespace(index_id=INDEX, spot=100.0, realized_vol=1.0, ticker=t) for t in strikes]
        monkeypatch.setattr(sbe_demo, "filter_crypto_surface_with_replay_gates",
                            lambda surf, **_k: [(SimpleNamespace(ticker=surf.ticker), "yes", 0.50, 100.0)])
        self.monkeypatch, self.surfaces = monkeypatch, surfaces

    def read(self, _min_ts):
        if self.fails:
            raise KalshiError(503, "unavailable", "/portfolio/orders")
        self.runner._exchange_portfolio_value_usd = self.value
        resting = {o.client_order_id for o in self.runner.live_orders.values()}
        return resting, {}, {0: OTHER_SHARD_CASH, 2: self.cash}, [], None if self.positions is None else dict(self.positions)

    def holds(self, ticker, contracts, *, on_record=None):
        self.positions[ticker] = contracts
        self.value += abs(contracts) * 0.5
        if on_record:
            self.runner._record_fill_inventory(ticker, "yes" if on_record > 0 else "no", 0.5, abs(on_record))

    def fill(self, order):
        self.positions[order.ticker] = order.contracts
        self.value += order.price * order.contracts
        self.cash -= order.price * order.contracts
        self.runner.handle_main_event(sbe.FillEvent(
            sid=1, seq=1, sending_ts_ms=0, request_id=None, exchange_index=2, event_ts_ms=1, yes_price=order.price,
            count=order.contracts, fee_cost=0.0, post_position=order.contracts, is_taker=False, side="bid",
            purchased_side="yes", action="buy", subaccount=0, trade_id=f"t-{order.client_order_id}",
            order_id=order.exchange_order_id, market_ticker=order.ticker, client_order_id=order.client_order_id))

    async def reconcile(self):
        with contextlib.suppress(KalshiError):
            await self.runner._reconcile_once()

    async def one_pass(self, fills=False):
        stop, before = asyncio.Event(), set(self.runner.live_orders)

        def scan(*_a, **_k):
            stop.set()
            return self.surfaces

        self.monkeypatch.setattr(sbe_demo.crypto_pricer, "scan_live_crypto", scan)
        await self.runner._crypto_loop(SimpleNamespace(connected=False), stop)
        placed = [o for coid, o in self.runner.live_orders.items() if coid not in before]
        if fills:
            for order in placed:
                self.fill(order)
        return [o.ticker for o in placed]

    def seconds_later(self, seconds):
        for ticker in self.runner._last_fill_recorded_at:
            self.runner._last_fill_recorded_at[ticker] -= seconds
        self.runner._holdings_unsure_from -= seconds
        self.runner._fills_maybe_not_in_balances = [
            (at - seconds, *fill) for at, *fill in self.runner._fills_maybe_not_in_balances]
        for awaited in self.runner._fills_awaited.values():
            awaited.since -= seconds

    async def passes(self, n, *, fills=False, apart=sbe_demo.MAY_STILL_BOOK_S + 1):
        placed = []
        for _ in range(n):
            self.seconds_later(apart)
            await self.reconcile()
            placed += await self.one_pass(fills)
        return placed

    def quotes(self, n=2, *, fills=False):
        return asyncio.run(self.passes(n, fills=fills))

    def waits(self):
        return self.runner.store.con.execute(
            "SELECT COUNT(*) AS n FROM sbe_demo_events WHERE kind='crypto_waits_for_positions'").fetchone()["n"]


@pytest.fixture
def crypto(tmp_path, monkeypatch):
    made = []

    def make(*args, **kwargs):
        made.append(Crypto(tmp_path, monkeypatch, *args, **kwargs))
        return made[-1]

    yield make
    for one in made:
        one.runner.store.close()


def test_a_strike_already_held_is_not_bought_again(crypto):
    assert crypto(["KXBTCD-A"], cash=150.0).quotes(8, fills=True) == ["KXBTCD-A"]


@pytest.mark.parametrize("fills", [True, False])
@pytest.mark.parametrize("limits, orders", [
    (dict(cash=100.0, reserve=20.0), 3),
    (dict(cash=1000.0, bankroll=60.0), 2),
])
def test_crypto_keeps_the_cash_reserve_and_the_bankroll_limit(crypto, fills, limits, orders):
    assert crypto(**limits).quotes(8, fills=fills) == STRIKES[:orders]


def test_after_a_fill_nothing_new_is_placed_until_cash_and_positions_are_read_again(crypto):
    bot = crypto(cash=100.0, reserve=20.0)

    async def scenario():
        first = await bot.passes(1, fills=True)
        between_reads = [await bot.one_pass(fills=True) for _ in range(3)]
        bot.cash += 50.0
        return first, between_reads, await bot.passes(1)

    assert asyncio.run(scenario()) == (STRIKES[:3], [[], [], []], STRIKES[3:5])
    assert bot.waits() == 3


def test_positions_read_within_seconds_of_a_fill_may_miss_it_so_nothing_is_placed_on_them(crypto):
    bot = crypto(cash=100.0, reserve=20.0)

    async def scenario():
        first = await bot.passes(1, fills=True)
        bot.cash += 50.0
        return first, await bot.passes(2, apart=sbe_demo.MAY_STILL_BOOK_S / 2 - 1), await bot.passes(1)

    assert asyncio.run(scenario()) == (STRIKES[:3], [], STRIKES[3:5])
    assert bot.waits() == 2


def test_what_other_engines_hold_counts_towards_the_bankroll_but_not_the_crypto_shards_cash(crypto):
    bot = crypto(cash=100.0, bankroll=100.0)
    asyncio.run(bot.runner._place_live_order(engine="lip", ticker="KXFAKE-T1", side="no", price=0.5, contracts=80))
    assert bot.quotes() == STRIKES[:2]


@pytest.mark.parametrize("contracts", [50.0, -50.0])
@pytest.mark.parametrize("skip_held, expected", [(True, STRIKES[1:3]), (False, STRIKES[:2])])
def test_a_held_position_counts_whichever_side_it_is_on(crypto, contracts, skip_held, expected):
    bot = crypto(bankroll=80.0)
    bot.runner.cfg.skip_held_markets = skip_held
    bot.holds(STRIKES[0], contracts, on_record=contracts)
    assert bot.quotes() == expected


@pytest.mark.parametrize("contracts", [50.0, -50.0])
def test_a_position_only_the_exchange_knows_counts_at_the_most_it_can_have_cost(crypto, contracts):
    bot = crypto(bankroll=80.0)
    bot.holds(STRIKES[0], contracts)
    assert bot.quotes() == STRIKES[1:2]


@pytest.mark.parametrize("on_record, expected", [(20.0, STRIKES[1:3]), (-20.0, STRIKES[1:2])])
def test_the_part_the_bot_has_no_record_of_is_counted_on_top(crypto, on_record, expected):
    bot = crypto(bankroll=80.0)
    bot.holds(STRIKES[0], 40.0, on_record=on_record)
    assert bot.quotes() == expected


@pytest.mark.parametrize("shares_account, orders", [(True, 1), (False, 0)])
def test_a_position_outside_crypto_that_is_not_on_record_takes_room_unless_the_account_is_shared(crypto, shares_account, orders):
    bot = crypto(bankroll=30.0)
    bot.runner.cfg.shares_account = shares_account
    bot.holds("KXFAKE-T1", 500.0)
    assert bot.quotes() == STRIKES[:orders]


@pytest.mark.parametrize("unknown", [
    dict(fails=True),
    dict(positions=None),
    dict(positions={}, value=25.0),
    dict(positions={}, value=None),
])
def test_nothing_is_placed_while_the_positions_are_unknown(crypto, unknown):
    bot = crypto()

    async def scenario():
        vars(bot).update(unknown)
        never_read = await bot.one_pass()
        unread = await bot.passes(2)
        vars(bot).update(positions={STRIKES[0]: 50.0}, value=25.0, fails=False)
        known = await bot.passes(1)
        bot.runner.live_orders.clear()
        vars(bot).update(unknown)
        return never_read, unread, known, await bot.passes(2)

    assert asyncio.run(scenario()) == ([], [], STRIKES[1:], [])
    assert bot.waits() == 5


def test_an_empty_answer_is_doubted_until_a_second_one_agrees(crypto):
    bot = crypto(bankroll=30.0)
    bot.runner._record_fill_inventory(STRIKES[0], "yes", 0.5, 50.0)

    async def scenario():
        return await bot.passes(1), await bot.passes(1)

    assert asyncio.run(scenario()) == ([], STRIKES[:1])


def test_a_restart_while_holding_waits_for_the_exchange_and_then_counts_the_position(crypto):
    before = crypto(bankroll=60.0)
    assert before.quotes(2, fills=True) == STRIKES[:2]

    after = crypto(bankroll=80.0)
    assert after.runner._total_open_inventory_cost() == 50.0

    async def scenario():
        not_read_yet = [await after.one_pass() for _ in range(2)]
        after.positions, after.value = before.positions, before.value
        return not_read_yet, await after.passes(3)

    assert asyncio.run(scenario()) == ([[], []], STRIKES[2:3])
