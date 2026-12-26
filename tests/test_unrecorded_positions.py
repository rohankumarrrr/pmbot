from __future__ import annotations

import asyncio
import signal
import sqlite3
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from pmbot import cli, sbe_demo
from pmbot.kalshi import sbe
from pmbot.kalshi.async_exec import DEMO
from pmbot.kalshi.client import KalshiClient
from pmbot.sbe_demo import MAY_STILL_BOOK_S, DemoGateConfig, SBEDemoGateRunner
from pmbot.sbe_live import LiveSBEConfig, SBELiveRunner
from test_cash_after_a_fill import order_update
from test_graceful_stop import FakeExchange, SilentStream, _executor, _pem

COST = 25.0


class Exchange(FakeExchange):
    def __init__(self) -> None:
        super().__init__()
        self.orders: dict[str, dict] = {}
        self.fills: list[dict] = []
        self.positions: dict[str, float] = {}
        self.cash, self.value = 500.0, 0.0
        self.refused: set[str] = set()
        self.reads: list[tuple[str, dict]] = []

    def fill(self, order_id: str, contracts: float = 50.0) -> None:
        order = self.orders[order_id]
        sign = 1 if order["side"] == "bid" else -1
        self.positions[order["ticker"]] = self.positions.get(order["ticker"], 0.0) + sign * contracts
        self.cash, self.value = self.cash - 0.5 * contracts, self.value + 0.5 * contracts
        order["filled"] += contracts
        if order["filled"] >= float(order["count"]):
            order["status"] = "executed"
            self.resting.pop(order_id, None)
        self.fills.append({
            "fill_id": f"f{len(self.fills)}", "order_id": order_id, "ticker": order["ticker"], "count_fp": f"{contracts:.2f}",
            "outcome_side": "yes" if sign > 0 else "no", "yes_price_dollars": "0.50", "no_price_dollars": "0.50",
            "fee_cost": "0", "ts": time.time()})

    def book(self, order_id: str, body: dict) -> None:
        self.orders[order_id] = {**body, "status": "resting", "filled": 0.0}

    def cancel_entry(self, item: dict) -> dict:
        entry = super().cancel_entry(item)
        if not entry.get("error") and (order := self.orders.get(entry["order_id"])):
            order["status"] = "canceled"
            entry["reduced_by"] = f"{float(order['count']) - order['filled']:.2f}"
        return entry

    def read(self, request: httpx.Request) -> httpx.Response:
        name, params = request.url.path.split("/portfolio/")[-1], dict(request.url.params)
        self.reads.append((name, params))
        if name in self.refused:
            return httpx.Response(400, json={"error": {"code": "refused"}})
        if name == "balance":
            return httpx.Response(200, json={"balance_dollars": str(self.cash), "portfolio_value_dollars": str(self.value)})
        if name == "positions":
            rows = [{"ticker": t, "position_fp": f"{q:.2f}"} for t, q in self.positions.items()]
            return httpx.Response(200, json={"market_positions": rows})
        if name == "fills":
            return httpx.Response(200, json={"fills": [f for f in self.fills if f["ts"] >= float(params.get("min_ts", 0))]})
        assert name == "orders", request.url
        rows = [
            {"order_id": oid, "client_order_id": o["client_order_id"], "ticker": o["ticker"], "status": o["status"],
             "fill_count_fp": f"{o['filled']:.2f}"}
            for oid, o in self.orders.items()
            if params.get("status", o["status"]) == o["status"] and params.get("ticker", o["ticker"]) == o["ticker"]]
        return httpx.Response(200, json={"orders": rows})


@pytest.fixture
def exchange():
    return Exchange()


@pytest.fixture
def start(tmp_path, exchange):
    running = []

    def _start(**cfg) -> SBEDemoGateRunner:
        pem = _pem()
        config = DemoGateConfig(**{**dict(
            db_path=str(tmp_path / "positions.sqlite"), bankroll_usd=1000.0, min_free_cash_usd=0.0, max_quote_usd=COST,
            contracts_per_side=50, enable_crypto=False, enable_weather=False), **cfg})
        client = KalshiClient(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(exchange.read), max_rps=10000)
        runner = SBEDemoGateRunner(config, sync_client=client, executor=_executor(exchange, pem))
        runner._shard_balances = {0: exchange.cash, 2: exchange.cash}
        running.append(runner)
        return runner

    yield _start
    for runner in running:
        runner.store.close()


def seconds_later(runner, seconds: float) -> None:
    for ticker in runner._last_fill_recorded_at:
        runner._last_fill_recorded_at[ticker] -= seconds
    runner._fills_maybe_not_in_balances = [(at - seconds, *fill) for at, *fill in runner._fills_maybe_not_in_balances]
    for awaited in runner._fills_awaited.values():
        awaited.since -= seconds
    runner._holdings_unsure_from -= seconds


async def reconciles(runner, n: int = 1, apart: float = 60.0) -> None:
    for _ in range(n):
        seconds_later(runner, apart)
        await runner._reconcile_once()


async def place(runner, ticker: str = "KXFAKE-T1", *, engine: str = "lip", side: str = "no", closing: bool = False):
    return await runner._place_live_order(engine=engine, ticker=ticker, side=side, price=0.5, contracts=50, closing=closing)


async def place_and_lose_the_answer(runner, exchange, *, filled: float = 50.0, booked: bool = True, **kwargs) -> str:
    async def answer_lost():
        order_id = f"ex-{len(exchange.placed)}"
        if booked:
            exchange.book(order_id, exchange.placed[-1])
            if filled:
                exchange.fill(order_id, filled)
        else:
            exchange.resting.pop(order_id, None)
        raise httpx.ReadTimeout("no answer")

    exchange.after_accept = answer_lost
    try:
        assert await place(runner, **kwargs) is None
    finally:
        exchange.after_accept = None
    return exchange.placed[-1]["client_order_id"]


def events(runner, kind: str) -> list[str]:
    return [r["detail"] for r in runner.store.con.execute("SELECT detail FROM sbe_demo_events WHERE kind = ?", [kind])]


def status_of(runner, client_order_id: str) -> str | None:
    row = runner.store.con.execute("SELECT status FROM sbe_demo_orders WHERE client_order_id = ?", [client_order_id]).fetchone()
    return row and row["status"]


def difference(runner) -> tuple:
    beat = runner.heartbeat_dict()
    return beat["position_diff_markets"], beat["position_diff_contracts"]


@pytest.mark.parametrize("engine", ["lip", "wth"])
def test_a_fill_nobody_announced_on_an_unanswered_order_is_recorded(start, exchange, engine):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        coid = await place_and_lose_the_answer(bot, exchange, engine=engine)
        rooms = []
        for _ in range(4):
            await reconciles(bot)
            rooms.append(bot._room(0))
        again = await place(bot, engine=engine)
        return bot, coid, rooms, again

    bot, coid, rooms, again = asyncio.run(scenario())
    assert bot.net_positions["KXFAKE-T1"] == -50.0 and bot._total_open_inventory_cost() == COST
    assert rooms == [30.0 - COST] * 4 and again is None
    assert bot._fills_awaited == {} and status_of(bot, coid) == "filled"
    rows = bot.store.con.execute("SELECT engine, contracts, source FROM sbe_demo_fills").fetchall()
    assert [tuple(r) for r in rows] == [(engine, 50.0, "rest_reconcile")]
    assert difference(bot) == (0, 0.0)


def test_a_fill_is_found_however_long_the_exchange_could_not_be_read(start, exchange):
    async def scenario():
        bot = start()
        await reconciles(bot)
        await place_and_lose_the_answer(bot, exchange)
        exchange.fills[0]["ts"] -= 3600
        for lost in bot._fills_awaited.values():
            lost.order.placed_ts -= 3601
        exchange.refused = {"orders"}
        for _ in range(3):
            with pytest.raises(Exception):
                await reconciles(bot)
        exchange.refused = set()
        await reconciles(bot, 2)
        return bot

    assert asyncio.run(scenario()).net_positions["KXFAKE-T1"] == -50.0


def test_an_unanswered_order_that_never_arrived_stops_counting_after_two_lookups(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        coid = await place_and_lose_the_answer(bot, exchange, booked=False)
        await reconciles(bot, apart=MAY_STILL_BOOK_S - 5)
        rooms = [bot._room(0)]
        for _ in range(2):
            await reconciles(bot)
            rooms.append(bot._room(0))
        return rooms, status_of(bot, coid), await place(bot) is not None

    assert asyncio.run(scenario()) == ([5.0, 5.0, 30.0], "never_booked", True)


def test_an_unanswered_order_keeps_counting_while_it_cannot_be_looked_up(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        await place_and_lose_the_answer(bot, exchange, booked=False)
        bot.client.orders = lambda **params: iter(()) if "ticker" not in params else 1 / 0
        await reconciles(bot, 5)
        return bot._room(0), len(events(bot, "order_lookup_error"))

    assert asyncio.run(scenario()) == (5.0, 5)


def test_a_lookup_that_hangs_holds_nothing_up_and_is_used_when_it_answers(start, exchange, monkeypatch):
    monkeypatch.setattr(sbe_demo, "MAX_LOOKUP_WAIT_S", 0.05)
    release, lookups = threading.Event(), []

    async def scenario():
        bot = start(bankroll_usd=30.0)
        await place_and_lose_the_answer(bot, exchange)
        read = bot._look_up_orders_sync

        def slow(orders):
            lookups.append(orders)
            release.wait(5)
            return read(orders)

        bot._look_up_orders_sync = slow
        began = time.monotonic()
        await reconciles(bot, 3)
        took_s, room = time.monotonic() - began, bot._room(0)
        release.set()
        await reconciles(bot, 2)
        return took_s, room, bot.net_positions["KXFAKE-T1"]

    took_s, room, held = asyncio.run(scenario())
    assert took_s < 2 and room == 5.0 and held == -50.0 and len(lookups) == 1


def test_an_order_the_lookup_misses_keeps_counting_while_its_contracts_are_held(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        await place_and_lose_the_answer(bot, exchange)
        exchange.orders.clear()
        exchange.fills.clear()
        await reconciles(bot, 5)
        return bot._room(0), await place(bot)

    assert asyncio.run(scenario()) == (5.0, None)


def test_an_unanswered_order_that_rests_is_cancelled_and_only_its_fill_counts(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        coid = await place_and_lose_the_answer(bot, exchange, filled=20.0)
        await reconciles(bot, 2)
        return bot, coid

    bot, coid = asyncio.run(scenario())
    assert exchange.resting == {} and bot.net_positions["KXFAKE-T1"] == -20.0
    assert bot._fills_awaited == {} and bot._room(0) == 30.0 - 10.0
    assert status_of(bot, coid) == "canceled"


def test_a_restart_still_looks_for_an_unanswered_order(start, exchange):
    async def scenario():
        await place_and_lose_the_answer(start(bankroll_usd=30.0), exchange)
        restarted = start(bankroll_usd=30.0)
        at_once = restarted._room(0)
        await reconciles(restarted, 2)
        return at_once, restarted.net_positions["KXFAKE-T1"], restarted._total_open_inventory_cost()

    assert asyncio.run(scenario()) == (5.0, -50.0, COST)


def test_a_stop_before_the_first_read_cancels_an_unanswered_order_of_the_last_run(start, exchange):
    async def scenario():
        await place_and_lose_the_answer(start(), exchange, filled=0.0)
        restarted = start()
        restarted._track_orders_the_ledger_lists()
        await restarted._cancel_tracked_orders_once()
        return exchange.resting

    assert asyncio.run(scenario()) == {}


@pytest.mark.parametrize("filled", [50.0, 20.0])
def test_a_fill_on_an_unanswered_order_is_still_found_after_a_stop(start, exchange, filled):
    async def scenario():
        await place_and_lose_the_answer(start(), exchange, filled=filled)
        stopped = start()
        stopped._track_orders_the_ledger_lists()
        for order in stopped.live_orders.values():
            order.placed_ts -= MAY_STILL_BOOK_S + 1
        assert await stopped._cancel_tracked_orders_once()
        restarted = start()
        await reconciles(restarted, 2)
        return exchange.resting, restarted.net_positions["KXFAKE-T1"], restarted._fills_awaited

    assert asyncio.run(scenario()) == ({}, -filled, {})


@pytest.mark.parametrize("answer", [{"status": "canceled"}, {"fill_count_fp": "0.00"}, {"status": "new", "fill_count_fp": "0.00"}])
def test_a_lookup_that_does_not_say_how_the_order_ended_settles_nothing(start, exchange, answer):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        coid = await place_and_lose_the_answer(bot, exchange, filled=0.0)
        exchange.orders.clear()
        bot._look_up_orders_sync = lambda _orders: ({"KXFAKE-T1": {coid: {"order_id": "ex-1", **answer}}}, [])
        await reconciles(bot, 3)
        return bot._room(0)

    assert asyncio.run(scenario()) == 5.0


def test_the_stream_settles_an_unanswered_order(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        coid = await place_and_lose_the_answer(bot, exchange, filled=0.0)
        update = order_update(bot._fills_awaited[coid].order, "canceled", 0.0)
        update.order_id = "ex-1"
        bot.handle_main_event(update)
        return bot._fills_awaited, status_of(bot, coid)

    assert asyncio.run(scenario()) == ({}, "canceled")


def test_a_lease_that_ran_out_unfilled_stops_counting_at_the_next_check(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        await reconciles(bot)
        order = await place(bot)
        exchange.book(order.exchange_order_id, exchange.placed[-1])
        order.placed_ts -= 900
        exchange.orders[order.exchange_order_id]["status"] = "canceled"
        exchange.resting.clear()
        await bot._reconcile_once()
        return bot.live_orders, bot._fills_awaited, bot._room(0)

    assert asyncio.run(scenario()) == ({}, {}, 30.0)


def test_an_order_reported_filled_counts_until_its_fill_is_recorded(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0)
        await reconciles(bot)
        order = await place(bot)
        exchange.book(order.exchange_order_id, exchange.placed[-1])
        exchange.fill(order.exchange_order_id)
        late, exchange.fills = exchange.fills, []
        order.placed_ts -= 900
        await reconciles(bot, 4)
        before = bot._room(0), bot.net_positions["KXFAKE-T1"]
        exchange.fills = late
        await reconciles(bot)
        return before, (bot._room(0), bot.net_positions["KXFAKE-T1"]), bot._fills_awaited

    assert asyncio.run(scenario()) == ((5.0, 0.0), (5.0, -50.0), {})


@pytest.mark.parametrize("held, on_record, dollars, markets, contracts", [
    ({"KXOTHER-T1": -30.0}, {}, 30.0, 1, 30.0),
    ({"KXOTHER-T1": 30.0}, {"KXOTHER-T1": ("yes", 10.0)}, 20.0 + 5.0, 1, 20.0),
    ({"KXOTHER-T1": 30.0}, {"KXOTHER-T1": ("no", 10.0)}, 30.0 + 5.0, 1, 40.0),
    ({"KXOTHER-T1": 30.0}, {"KXOTHER-T1": ("yes", 30.0)}, 15.0, 0, 0.0),
    ({"KXOTHER-T1": 10.0}, {"KXOTHER-T1": ("yes", 30.0)}, 15.0, 1, 20.0),
])
def test_what_the_exchange_holds_beyond_the_record_counts_at_a_dollar_a_contract(
        start, exchange, held, on_record, dollars, markets, contracts):
    async def scenario():
        bot = start(bankroll_usd=100.0)
        for ticker, (side, qty) in on_record.items():
            bot._record_fill_inventory(ticker, side, 0.5, qty)
        exchange.positions, exchange.value = dict(held), 15.0
        await reconciles(bot, 3)
        return bot

    bot = asyncio.run(scenario())
    assert bot._room(0) == pytest.approx(100.0 - dollars)
    assert difference(bot) == (markets, contracts)
    assert len(events(bot, "position_off_record")) == (dollars > 15.0)


@pytest.mark.parametrize("engine", ["lip", "wth", "cry"])
def test_a_market_with_contracts_off_the_record_is_not_opened(start, exchange, engine):
    async def scenario():
        bot = start()
        exchange.positions, exchange.value = {"KXFAKE-T1": -3.0}, 1.5
        await reconciles(bot)
        return await place(bot, engine=engine), await place(bot, "KXFAKE-T2", engine=engine) is not None

    assert asyncio.run(scenario()) == (None, True)


def test_a_closing_order_may_still_go_out_in_such_a_market(start, exchange):
    async def scenario():
        bot = start()
        exchange.positions, exchange.value = {"KXFAKE-T1": -3.0}, 1.5
        await reconciles(bot)
        return await place(bot, side="yes", closing=True)

    assert asyncio.run(scenario()) is not None


def test_a_recorded_fill_is_not_taken_for_one_off_the_record(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=100.0)
        await reconciles(bot)
        rooms = []
        for side in ("no", "yes"):
            bot._record_fill_inventory("KXFAKE-T1", side, 0.5, 50.0)
            rooms.append(bot._room(0))
            exchange.positions = dict(bot.net_positions)
            exchange.value = 25.0 if side == "no" else 0.0
            await reconciles(bot)
            rooms.append(bot._room(0))
        return rooms, events(bot, "position_off_record")

    assert asyncio.run(scenario()) == ([75.0, 75.0, 100.0, 100.0], [])


class OnePass:
    looked = False

    def is_set(self) -> bool:
        self.looked, looked = True, self.looked
        return looked

    async def wait(self) -> bool:
        return True


async def one_reward_pass(bot, candidates) -> set[str]:
    bot._select_demo_lip_candidates_sync = lambda: [(ticker, "no", 0.5, 50.0, 0.9) for ticker in candidates]
    await bot._lp_refresh_loop(SimpleNamespace(connected=False), OnePass())
    return {order.ticker for order in bot.live_orders.values()}


def test_the_reward_engine_skips_markets_off_the_record_and_keeps_to_the_room(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=60.0)
        exchange.positions, exchange.value = {"KXFAKE-T1": -30.0}, 15.0
        await reconciles(bot)
        return await one_reward_pass(bot, ["KXFAKE-T1", "KXFAKE-T2", "KXFAKE-T3"]), events(bot, "order_over_limit")

    assert asyncio.run(scenario()) == ({"KXFAKE-T2"}, [])


def streamed_fill(bot, body, order_id, contracts=50.0, trade_id="f0") -> None:
    bot.handle_main_event(sbe.FillEvent(
        sid=1, seq=1, sending_ts_ms=0, request_id=None, exchange_index=0, event_ts_ms=1, yes_price=0.5, count=contracts,
        fee_cost=0.0, post_position=contracts, is_taker=False, side=body["side"], action="buy", subaccount=0,
        purchased_side="yes" if body["side"] == "bid" else "no", trade_id=trade_id, order_id=order_id,
        market_ticker=body["ticker"], client_order_id=body["client_order_id"]))


def fills_on_record(bot) -> list[tuple]:
    return [tuple(r) for r in bot.store.con.execute("SELECT engine, side, price, contracts FROM sbe_demo_fills")]


async def one_weather_pass(bot, monkeypatch, candidates) -> list[str]:
    found = [(SimpleNamespace(ticker=t, event_ticker=t.rsplit("-", 1)[0]), "yes", 0.5, 0.1) for t in candidates]
    monkeypatch.setattr(sbe_demo.weather_anchor, "scan_live_weather", lambda *_a, **_k: [])
    monkeypatch.setattr(sbe_demo, "select_weather_execution_candidates", lambda *_a, **_k: found)
    bot._fee_guard_ok = True
    bot._fee_guard_tried.set()
    await bot._weather_loop(SimpleNamespace(connected=False), OnePass())
    return sorted(o.ticker for o in bot.live_orders.values() if o.engine == "wth")


@pytest.fixture
def stop_signal(monkeypatch):
    def not_handled(*_args) -> None:
        raise AssertionError("the stop would have killed the process")

    monkeypatch.setattr(sbe_demo, "KalshiSBEStream", SilentStream)
    before = signal.signal(signal.SIGTERM, not_handled)
    yield lambda: signal.raise_signal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, before)


def test_on_a_shared_account_another_bots_crypto_shrinks_only_crypto(start, exchange, monkeypatch):
    async def scenario():
        bot = start(bankroll_usd=60.0, shares_account=True)
        exchange.positions, exchange.value = {"KXBTCD-26DEC2517-T99999": 60.0}, 30.0
        await reconciles(bot, 2)
        rooms = bot._room(0), bot._room(2)
        rewards = await one_reward_pass(bot, ["KXFAKE-T1"])
        bot.live_orders.clear()
        return rooms, rewards, await one_weather_pass(bot, monkeypatch, ["KXHIGHNY-26DEC25-T50"])

    assert asyncio.run(scenario()) == ((60.0, 0.0), {"KXFAKE-T1"}, ["KXHIGHNY-26DEC25-T50"])


@pytest.mark.parametrize("shared", [True, False])
def test_a_stop_that_confirms_nothing_keeps_an_unanswered_order_to_look_for(start, exchange, monkeypatch, stop_signal, shared):
    monkeypatch.setattr(sbe_demo, "MAX_STOP_CANCEL_S", 1.0)
    monkeypatch.setattr(sbe_demo, "MAX_STOP_READ_WAIT_S", 0.2)

    async def scenario():
        bot = start(bankroll_usd=30.0, shares_account=shared)

        async def stop_then_lose_the_answer():
            exchange.book("ex-1", exchange.placed[-1])
            exchange.fill("ex-1")
            stop_signal()
            await asyncio.sleep(0.05)
            raise httpx.ReadTimeout("no answer")

        def unreachable(_items):
            raise httpx.ConnectError("unreachable")

        bot._run_fee_guard = lambda: asyncio.sleep(0, True)
        bot._select_demo_lip_candidates_sync = lambda: [("KXFAKE-T1", "no", 0.5, 50.0, 0.9)]
        exchange.after_accept, exchange.cancel_override, exchange.groups_work = stop_then_lose_the_answer, unreachable, False
        async with asyncio.timeout(20):
            await bot.run()
        bot.store = SimpleNamespace(close=lambda: None)
        exchange.after_accept = exchange.cancel_override = None
        restarted = start(bankroll_usd=30.0, shares_account=shared)
        status = status_of(restarted, exchange.placed[-1]["client_order_id"])
        await reconciles(restarted, 3)
        return status, fills_on_record(restarted), restarted._room(0), await place(restarted)

    assert asyncio.run(scenario()) == ("unanswered", [("lip", "no", 0.5, 50.0)], 5.0, None)


def test_a_stop_cancels_an_order_that_got_no_answer_earlier(start, exchange):
    async def scenario():
        bot = start()
        await reconciles(bot)
        coid = await place_and_lose_the_answer(bot, exchange, filled=0.0)
        exchange.groups_work = False
        bot._stopping = True
        bot._track_orders_the_ledger_lists()
        await bot._cancel_then_end_tasks([asyncio.create_task(asyncio.sleep(0))])
        return exchange.resting, status_of(bot, coid), events(bot, "stop_before_orders_were_read")

    assert asyncio.run(scenario()) == ({}, "cancelled", [])


@pytest.mark.parametrize("looked_up", [False, True])
def test_a_restart_before_the_fill_is_recorded_still_counts_it(start, exchange, looked_up):
    async def scenario():
        bot = start(bankroll_usd=30.0, shares_account=True)
        coid = await place_and_lose_the_answer(bot, exchange, filled=20.0)
        exchange.orders["ex-1"]["status"] = "canceled"
        if looked_up:
            await reconciles(bot)
        restarted = start(bankroll_usd=30.0, shares_account=True)
        exchange.refused = {"fills"}
        with pytest.raises(Exception):
            await reconciles(restarted)
        counted = restarted._room(0) < 30.0, await place(restarted)
        exchange.refused = set()
        await reconciles(restarted, 3)
        return counted, restarted._room(0), status_of(restarted, coid), restarted._fills_awaited

    assert asyncio.run(scenario()) == ((True, None), 20.0, "canceled", {})


def test_a_streamed_fill_of_the_last_runs_unanswered_order_is_recorded_as_its_own(start, exchange):
    async def scenario():
        coid = await place_and_lose_the_answer(start(), exchange, filled=0.0)
        restarted = start()
        streamed_fill(restarted, exchange.placed[-1], "ex-1", 20.0)
        half_way = status_of(restarted, coid), restarted._fills_awaited[coid].contracts
        streamed_fill(restarted, exchange.placed[-1], "ex-1", 30.0, "f1")
        return half_way, fills_on_record(restarted), "KXFAKE-T1" in restarted._last_opening_fill_ts, status_of(restarted, coid)

    assert asyncio.run(scenario()) == (
        ("unanswered", 30.0), [("lip", "no", 0.5, 20.0), ("lip", "no", 0.5, 30.0)], True, "filled")


@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize("filled, status", [(50.0, "filled"), (20.0, None)])
def test_a_fill_streamed_before_the_answer_counts_once(start, exchange, answered, filled, status):
    async def scenario():
        bot = start(bankroll_usd=30.0)

        async def fill_first():
            exchange.book("ex-1", exchange.placed[-1])
            exchange.fill("ex-1", filled)
            streamed_fill(bot, exchange.placed[-1], "ex-1", filled)
            if not answered:
                raise httpx.ReadTimeout("no answer")
            return httpx.Response(201, json={"order_id": "ex-1", "status": "resting"})

        exchange.after_accept = fill_first
        await place(bot)
        exchange.after_accept = None
        coid = exchange.placed[-1]["client_order_id"]
        waiting = sum(o.remaining for o in bot.live_orders.values()) + sum(a.contracts for a in bot._fills_awaited.values())
        return fills_on_record(bot), bot._room(0), waiting, status_of(bot, coid)

    expected = status or ("resting" if answered else "unanswered")
    assert asyncio.run(scenario()) == ([("lip", "no", 0.5, filled)], 5.0, 50.0 - filled, expected)


def test_a_closing_order_that_filled_unanswered_opens_nothing_on_record(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=100.0)
        bot._unwind_open_inventory = lambda _positions: asyncio.sleep(0)
        bot._record_fill_inventory("KXFAKE-T1", "no", 0.5, 50.0)
        exchange.positions, exchange.value = {"KXFAKE-T1": -50.0}, 25.0
        await reconciles(bot, 2)
        await place_and_lose_the_answer(bot, exchange, side="yes", closing=True)
        exchange.positions, exchange.value = {}, 0.0
        rooms = []
        for _ in range(3):
            await reconciles(bot)
            rooms.append((bot.net_positions["KXFAKE-T1"], bot._room(0)))
        return rooms

    assert asyncio.run(scenario()) == [(-50.0, 75.0), (0.0, 100.0), (0.0, 100.0)]


def test_reward_and_weather_passes_leave_the_cash_that_crypto_quotes_hold(start, exchange, monkeypatch):
    async def scenario():
        bot = start()
        bot._refresh_balances_sync = lambda: {0: 30.0, 2: 100.0}
        bot._exchange_portfolio_value_usd = 0.0
        await reconciles(bot, 2)
        await bot._place_live_order(engine="cry", ticker="KXBTCD-X-T1", side="yes", price=0.4, contracts=50, exchange_index=2)
        await one_reward_pass(bot, ["KXFAKE-T1"])
        await one_weather_pass(bot, monkeypatch, ["KXHIGHNY-26DEC25-T50"])
        return [body["ticker"] for body in exchange.placed]

    assert asyncio.run(scenario()) == ["KXBTCD-X-T1"]


def test_a_positions_read_that_lags_a_closing_fill_raises_no_alarm(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=100.0)
        bot._unwind_open_inventory = lambda _positions: asyncio.sleep(0)
        bot._record_fill_inventory("KXFAKE-T1", "no", 0.5, 50.0)
        exchange.positions, exchange.value = {"KXFAKE-T1": -50.0}, 25.0
        await reconciles(bot, 2)
        bot._record_fill_inventory("KXFAKE-T1", "yes", 0.5, 50.0)
        await bot._reconcile_once()
        exchange.positions, exchange.value = {}, 0.0
        await reconciles(bot)
        return events(bot, "position_off_record"), bot._room(0)

    assert asyncio.run(scenario()) == ([], 100.0)


def test_an_unanswered_closing_order_is_the_only_one_in_its_market(start, exchange):
    async def scenario():
        bot = start(unwind_cooldown_s=0.0)
        bot._fetch_market_mids_sync = lambda tickers: dict.fromkeys(tickers, (0.48, 0.52))
        bot._record_fill_inventory("KXFAKE-T1", "no", 0.5, 50.0)
        exchange.positions, exchange.value = {"KXFAKE-T1": -50.0}, 25.0

        async def answer_lost():
            exchange.after_accept = None
            exchange.book("ex-1", exchange.placed[-1])
            raise httpx.ReadTimeout("no answer")

        exchange.after_accept = answer_lost
        await bot._reconcile_once()
        await bot._reconcile_once()
        while_unknown = len(exchange.placed)
        await reconciles(bot, 2)
        return while_unknown, len(exchange.placed), exchange.orders["ex-1"]["status"]

    assert asyncio.run(scenario()) == (1, 2, "canceled")


def test_a_closing_order_that_never_arrived_is_given_up_when_its_market_settles(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=100.0)
        bot._unwind_open_inventory = lambda _positions: asyncio.sleep(0)
        bot._record_fill_inventory("KXFAKE-T1", "no", 0.5, 50.0)
        exchange.positions, exchange.value = {"KXFAKE-T1": -50.0}, 25.0
        await reconciles(bot, 2)
        await place_and_lose_the_answer(bot, exchange, side="yes", closing=True, booked=False)
        exchange.positions, exchange.value = {}, 0.0
        await reconciles(bot, 3)
        return bot._fills_awaited, bot.net_positions["KXFAKE-T1"], bot._room(0)

    assert asyncio.run(scenario()) == ({}, 0.0, 100.0)


def test_a_streamed_fill_of_the_last_runs_order_keeps_its_engine(start, exchange):
    async def scenario():
        order = await place(start(), engine="wth")
        streamed_fill(start(), exchange.placed[-1], order.exchange_order_id)
        return fills_on_record(start())

    assert asyncio.run(scenario()) == [("wth", "no", 0.5, 50.0)]


def test_quotes_go_out_at_once_when_the_last_position_has_settled(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=60.0)
        bot._record_fill_inventory("KXFAKE-T1", "no", 0.5, 50.0)
        exchange.positions, exchange.value = {"KXFAKE-T1": -50.0}, 25.0
        await reconciles(bot, 2)
        held = bot._room(0)
        exchange.positions, exchange.value = {}, 0.0
        await reconciles(bot)
        return held, bot._room(0), await one_reward_pass(bot, ["KXFAKE-T2"])

    assert asyncio.run(scenario()) == (35.0, 60.0, {"KXFAKE-T2"})


def test_a_restart_after_everything_settled_quotes_at_once(start, exchange, monkeypatch):
    async def scenario():
        before = start()
        before.store.insert_fill(
            fill_id="old", client_order_id="sbe-lip-old", exchange_order_id="ex-old", engine="lip", ticker="KXSETTLED-T1",
            side="no", price=0.5, contracts=50.0, fee_cost=0.0, fill_ts=time.time() - 86400, source="sbe_fill")
        before.store.commit()
        bot = start()
        await bot._reconcile_once()
        rewards = await one_reward_pass(bot, ["KXFAKE-T1"])
        return rewards, await one_weather_pass(bot, monkeypatch, ["KXHIGHNY-26DEC25-T50"])

    assert asyncio.run(scenario()) == ({"KXFAKE-T1"}, ["KXHIGHNY-26DEC25-T50"])


def test_a_streamed_end_of_an_unanswered_order_leaves_the_ledger_unlocked(start, exchange):
    async def scenario():
        bot = start()
        coid = await place_and_lose_the_answer(bot, exchange, filled=0.0)
        update = order_update(bot._fills_awaited[coid].order, "canceled", 0.0)
        update.order_id = "ex-1"
        bot.handle_main_event(update)
        other = sqlite3.connect(bot.store.path, timeout=0.2)
        try:
            other.execute("CREATE TABLE another_process (x)")
            other.commit()
        finally:
            other.close()

    asyncio.run(scenario())


def test_an_unanswered_order_uses_up_its_events_place_at_once(start, exchange, monkeypatch):
    async def scenario():
        bot = start(weather_max_quotes_per_event=1)
        await reconciles(bot)

        async def answer_lost():
            exchange.after_accept = None
            raise httpx.ReadTimeout("no answer")

        exchange.after_accept = answer_lost
        await one_weather_pass(bot, monkeypatch, ["KXHIGHNY-26DEC25-T50", "KXHIGHNY-26DEC25-T60", "KXHIGHCHI-26DEC25-T50"])
        return [body["ticker"] for body in exchange.placed]

    assert asyncio.run(scenario()) == ["KXHIGHNY-26DEC25-T50", "KXHIGHCHI-26DEC25-T50"]


def test_an_unanswered_order_uses_up_its_familys_place_at_once(start, exchange):
    async def scenario():
        bot = start(lp_max_markets_per_family=1)
        await reconciles(bot)
        bot._allow_prod = True
        bot._select_prod_lip_candidates_sync = lambda _accrued: ({}, [
            (ticker, "no", 0.5, 50.0, 0.9, 0.0) for ticker in ("KXFAKE-A-T1", "KXFAKE-A-T2", "KXOTHER-B-T1")])

        async def answer_lost():
            exchange.after_accept = None
            raise httpx.ReadTimeout("no answer")

        exchange.after_accept = answer_lost
        await bot._lp_refresh_loop(SimpleNamespace(connected=False), OnePass())
        return [body["ticker"] for body in exchange.placed]

    assert asyncio.run(scenario()) == ["KXFAKE-A-T1", "KXOTHER-B-T1"]


def test_on_a_shared_account_nothing_opens_until_the_exchange_was_read(start, exchange):
    async def scenario():
        bot = start(shares_account=True)
        exchange.refused = {"orders"}
        with pytest.raises(Exception):
            await reconciles(bot)
        while_unread = await one_reward_pass(bot, ["KXFAKE-T1"])
        exchange.refused = set()
        await reconciles(bot)
        return while_unread, await one_reward_pass(bot, ["KXFAKE-T1"])

    assert asyncio.run(scenario()) == (set(), {"KXFAKE-T1"})


@pytest.mark.parametrize("shared, orders", [(False, set()), (True, {"KXFAKE-T1"})])
def test_reward_quotes_wait_until_positions_were_read_once(start, exchange, shared, orders):
    async def scenario():
        bot = start(shares_account=shared)
        exchange.refused = {"positions"}
        await reconciles(bot, 2)
        while_unread = await one_reward_pass(bot, ["KXFAKE-T1"])
        exchange.refused = set()
        await reconciles(bot)
        return while_unread, await one_reward_pass(bot, ["KXFAKE-T1"])

    assert asyncio.run(scenario()) == (orders, {"KXFAKE-T1"})


@pytest.mark.parametrize("held, orders", [
    ({}, {"KXHIGHNY-26DEC25-T50"}), ({"KXHIGHNY-26DEC25-T60": 4.0}, set()), ({"KXHIGHCHI-26DEC25-T60": 4.0}, {"KXHIGHNY-26DEC25-T50"})])
def test_a_market_off_the_record_uses_up_its_events_place(start, exchange, monkeypatch, held, orders):
    signal = SimpleNamespace(ticker="KXHIGHNY-26DEC25-T50", event_ticker="KXHIGHNY-26DEC25")
    monkeypatch.setattr(sbe_demo.weather_anchor, "scan_live_weather", lambda *_a, **_k: [])
    monkeypatch.setattr(sbe_demo, "select_weather_execution_candidates", lambda *_a, **_k: [(signal, "yes", 0.5, 0.1)])

    async def scenario():
        bot = start(weather_max_quotes_per_event=1)
        bot._fee_guard_ok = True
        bot._fee_guard_tried.set()
        exchange.positions, exchange.value = held, 2.0 * len(held)
        await reconciles(bot)
        await bot._weather_loop(SimpleNamespace(connected=False), OnePass())
        return {order.ticker for order in bot.live_orders.values()}

    assert asyncio.run(scenario()) == orders


def test_a_market_off_the_record_uses_up_its_familys_place(start, exchange):
    async def scenario():
        bot = start()
        exchange.positions, exchange.value = {"KXFAKE-26DEC-T1": 4.0}, 2.0
        await reconciles(bot)
        return bot._lp_family_counts([])

    assert list(asyncio.run(scenario()).values()) == [{"KXFAKE-26DEC-T1"}]


def test_a_failed_positions_read_keeps_what_the_last_one_showed(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=100.0)
        exchange.positions, exchange.value = {"KXOTHER-T1": -30.0}, 15.0
        await reconciles(bot)
        exchange.refused = {"positions"}
        await reconciles(bot, 3)
        return bot._room(0), difference(bot)

    assert asyncio.run(scenario()) == (70.0, (None, None))


def test_on_a_shared_account_another_bots_positions_do_not_count(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=100.0, shares_account=True)
        exchange.positions, exchange.value = {"KXOTHER-T1": -300.0, "KXFAKE-T1": 5.0}, 150.0
        await reconciles(bot, 2)
        return bot._room(0), difference(bot), await place(bot) is not None

    assert asyncio.run(scenario()) == (100.0, (None, None), True)


def test_on_a_shared_account_an_unanswered_fill_is_still_recorded(start, exchange):
    async def scenario():
        bot = start(bankroll_usd=30.0, shares_account=True)
        exchange.positions["KXFAKE-T1"] = 7.0
        await place_and_lose_the_answer(bot, exchange)
        await reconciles(bot, 3)
        return bot.net_positions["KXFAKE-T1"], bot._room(0)

    assert asyncio.run(scenario()) == (-50.0, 5.0)


@pytest.mark.parametrize("env, subaccount, shared", [("demo", None, True), ("demo", 2, False)])
def test_only_the_shared_demo_account_is_treated_as_shared(tmp_path, exchange, env, subaccount, shared):
    pem = _pem()
    client = KalshiClient(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(exchange.read))
    live = SBELiveRunner(
        LiveSBEConfig(env=env, db_path=str(tmp_path / "live.sqlite"), bankroll_usd=250.0, subaccount=subaccount),
        sync_client=client, executor=_executor(exchange, pem))
    runner = live.build_execution_runner()
    assert runner.cfg.shares_account is shared
    runner.store.close()


def test_the_demo_command_says_its_account_is_shared(monkeypatch, tmp_path):
    seen = []

    class Runner:
        def __init__(self, cfg):
            seen.append(cfg.shares_account)

        async def run(self):
            return {}

    monkeypatch.setattr(sbe_demo, "SBEDemoGateRunner", Runner)
    monkeypatch.setattr("sys.argv", ["pmbot", "sbe-demo", "--db", str(tmp_path / "x.sqlite")])
    cli.main()
    assert seen == [True]
