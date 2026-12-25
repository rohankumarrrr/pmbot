from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pmbot import sbe_demo
from pmbot.sbe_demo import is_market_quiet_for_entry
from test_crypto_limits import STRIKES, crypto  # noqa: F401  pytest finds the fixture by this name
from test_graceful_stop import FakeExchange, _demo_runner

TICKER = "KXFAKE-T1"


def late_fill(order, contracts, fill_id):
    return {"order_id": order.exchange_order_id, "fill_id": fill_id, "ticker": TICKER, "side": "yes",
            "count_fp": str(contracts), "yes_price_dollars": "0.5000"}


@pytest.mark.parametrize("late_fills, status, reason", [
    ([3.0], "cancelled", "sweep_detected"),
    ([3.0, 4.0], "cancelled", "sweep_detected"),
    ([3.0, 7.0], "filled", "rest_fill_sync"),
])
def test_a_cancelled_order_becomes_filled_only_when_all_of_it_filled(tmp_path, late_fills, status, reason):
    async def scenario():
        runner = _demo_runner(tmp_path, FakeExchange())
        order = await runner._place_live_order(engine="lip", ticker=TICKER, side="yes", price=0.5, contracts=10)
        runner.live_orders.clear()
        runner.store.mark_order_closed(order.client_order_id, status="cancelled", cancel_reason="sweep_detected")
        for n, contracts in enumerate(late_fills):
            fills = [late_fill(order, contracts, f"f-{n}")]
            runner._reconcile_sync = lambda _min_ts, fills=fills: (set(), {}, {0: 500.0}, fills, {TICKER: 10.0})
            await runner._reconcile_once()
        row = runner.store.con.execute("SELECT status, cancel_reason FROM sbe_demo_orders").fetchone()
        assert runner.net_positions[TICKER] == sum(late_fills)
        runner.store.close()
        return tuple(row)

    assert asyncio.run(scenario()) == (status, reason)


@pytest.mark.parametrize("day_ago, quiet", [
    ({"previous_yes_bid_dollars": "0.5000", "previous_yes_ask_dollars": "0.9500"}, False),
    ({"previous_yes_bid_dollars": "0.4800", "previous_yes_ask_dollars": "0.5200"}, True),
    ({"previous_price_dollars": "0.5000", "previous_yes_bid_dollars": "0.0500", "previous_yes_ask_dollars": "0.1000"}, True),
])
def test_a_market_without_a_trade_a_day_ago_is_compared_with_the_middle_of_its_book(day_ago, quiet):
    market = {"yes_bid_dollars": "0.4900", "yes_ask_dollars": "0.5100", "previous_price_dollars": "0.0000", **day_ago}
    assert is_market_quiet_for_entry(market) is quiet


def test_a_strike_that_already_has_an_order_does_not_hide_the_ones_above_it(crypto, monkeypatch):  # noqa: F811
    bot = crypto(["KXBTCD-A"])
    chosen = lambda surf, **_k: [(SimpleNamespace(ticker=t), "yes", 0.50, 100.0) for t in STRIKES[:3]]
    monkeypatch.setattr(sbe_demo, "filter_crypto_surface_with_replay_gates", chosen)
    bot.runner.cfg.crypto_max_quotes = 2
    asyncio.run(bot.runner._place_live_order(
        engine="cry", ticker=STRIKES[0], side="yes", price=0.5, contracts=50, exchange_index=2))
    assert bot.quotes(1) == STRIKES[1:2]


class FeeCheck:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def check_maker_fee_guard(self, _series):
        answer = self.answers[min(self.asked, len(self.answers) - 1)]
        self.asked += 1
        await asyncio.sleep(0.02)
        if isinstance(answer, Exception):
            raise answer
        return answer


VIOLATION = SimpleNamespace(series_ticker="KXFAKE")


@pytest.mark.parametrize("answers, scans", [
    ([[]], True),
    ([ConnectionError("synthetic")], False),
    ([[VIOLATION]], False),
    ([ConnectionError("synthetic"), []], True),
])
@pytest.mark.parametrize("engine", ["weather", "crypto"])
def test_weather_and_crypto_wait_for_a_fee_check_that_passed(tmp_path, monkeypatch, engine, answers, scans):
    guard, scanned_after = FeeCheck(*answers), []
    monkeypatch.setattr(sbe_demo, "AsyncKalshiExecutor", lambda: guard)
    monkeypatch.setattr(sbe_demo, "FEE_GUARD_RETRY_S", 0.02, raising=False)
    scan = lambda *_a, **_k: scanned_after.append(guard.asked) or []
    monkeypatch.setattr(sbe_demo.weather_anchor, "scan_live_weather", scan)
    monkeypatch.setattr(sbe_demo.crypto_pricer, "scan_live_crypto", scan)

    async def scenario():
        runner = _demo_runner(tmp_path, FakeExchange(), weather_refresh_s=0.05, crypto_refresh_s=0.05)
        del runner._run_fee_guard
        stop, stream = asyncio.Event(), SimpleNamespace(connected=False)
        loops = [runner._fee_guard_loop(stop), getattr(runner, f"_{engine}_loop")(stream, stop)]
        running = asyncio.gather(*loops)
        await asyncio.sleep(0.4)
        stop.set()
        await asyncio.wait_for(running, 5)
        runner.store.close()

    asyncio.run(scenario())
    assert bool(scanned_after) is scans
    assert not scans or scanned_after[0] >= len(answers)


def test_a_fee_check_that_fails_later_keeps_the_last_answer_and_is_repeated_soon(tmp_path, monkeypatch):
    guard = FeeCheck([], ConnectionError("synthetic"), ConnectionError("synthetic"), [VIOLATION], ConnectionError("synthetic"))
    monkeypatch.setattr(sbe_demo, "AsyncKalshiExecutor", lambda: guard)

    async def scenario():
        runner, answers = _demo_runner(tmp_path, FakeExchange()), []
        del runner._run_fee_guard
        for _ in range(5):
            passed = await runner._run_fee_guard()
            answers.append((passed, runner._fee_guard_ok))
        runner.store.close()
        return answers

    assert asyncio.run(scenario()) == [(True, True), (False, True), (False, True), (True, False), (False, False)]
