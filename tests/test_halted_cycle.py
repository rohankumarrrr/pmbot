import copy
import json
import time
import types

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot import catalog, config
from pmbot.execution.brokers import KalshiBroker
from pmbot.kalshi.client import KalshiClient
from pmbot.ledger.db import Ledger
from pmbot.portfolio import account
from pmbot.runner import Runner
from pmbot.universe import candidates
from test_exchange import FakeExchange, P

SETTINGS = config.load("config/settings.yaml")
T0 = 1_790_000_000
DAY = 86400
A, B, C, D, PAYS = "HELDAAAA-1-A", "HELDBBBB-1-B", "PARTIALC-1-C", "DECIDEDD-1-D", "PAYSREWD-1-P"


def iso(stamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))


def market(ticker: str, bid=0.40, ask=0.44, **kw) -> dict:
    return {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": "active", "market_type": "binary", "result": "",
            "title": f"Will {ticker} happen?", "yes_bid_dollars": f"{bid:.4f}", "yes_ask_dollars": f"{ask:.4f}",
            "yes_bid_size_fp": "500.00", "yes_ask_size_fp": "400.00", "last_price_dollars": "0.4200", "volume_fp": "900.00",
            "volume_24h_fp": "10.00", "open_interest_fp": "70.00", "open_time": iso(T0 - DAY), "close_time": iso(T0 + 30 * DAY),
            "expected_expiration_time": iso(T0 + 30 * DAY), "previous_price_dollars": "0.4200",
            "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}], "exchange_index": 0, **kw}


class Exchange:
    def __init__(self, others: int = 30):
        self.markets = {t: market(t) for t in [A, B, C, D, PAYS] + [f"OTHER{i:03d}-1-X" for i in range(others)]}
        self.history: dict[str, dict] = {}
        self.requests: list[httpx.URL] = []
        self.during = lambda n: None

    @property
    def paths(self) -> list[str]:
        return [u.path.removeprefix(P) for u in self.requests]

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req.url)
        self.during(len(self.requests))
        path, asked = self.paths[-1], (req.url.params.get("tickers") or "").split(",")
        if path == "/events":
            events: dict[str, list] = {}
            for m in self.markets.values():
                events.setdefault(m["event_ticker"], []).append(m)
            still_open = [{"event_ticker": e, "series_ticker": e.split("-")[0], "title": e, "markets": ms}
                          for e, ms in events.items() if any(m["status"] == "active" for m in ms)]
            start = int(req.url.params.get("cursor") or 0)
            return httpx.Response(200, json={"events": still_open[start:start + 20],
                                             "cursor": str(start + 20) if start + 20 < len(still_open) else ""})
        if path in ("/markets", "/historical/markets"):
            known = self.markets if path == "/markets" else self.history
            return httpx.Response(200, json={"markets": [known[t] for t in asked if t in known], "cursor": ""})
        if path == "/markets/trades":
            return httpx.Response(200, json={"trades": [], "cursor": ""})
        if path == "/incentive_programs":
            return httpx.Response(200, json={"incentive_programs": [
                {"market_ticker": PAYS, "series_ticker": "PAYSREWD", "start_date": iso(T0 - DAY), "end_date": iso(T0 + 9 * DAY),
                 "period_reward": 10_000_000, "target_size_fp": "1000.00", "discount_factor_bps": 5000}]})
        if path == "/markets/orderbooks":
            return httpx.Response(200, json={"orderbooks": [{"ticker": t, "orderbook_fp": {
                "yes_dollars": [["0.4000", "2000.00"]], "no_dollars": [["0.5500", "2000.00"]]}} for t in req.url.params.get_list("tickers")]})
        raise AssertionError(f"unexpected request {path}")


@pytest.fixture
def clock(monkeypatch):
    c = types.SimpleNamespace(now=T0, ids=0)

    def uuid4():
        c.ids += 1
        return types.SimpleNamespace(hex=f"id{c.ids:06d}")

    monkeypatch.setattr(time, "time", lambda: c.now)
    monkeypatch.setattr(time, "sleep", lambda s: setattr(c, "now", c.now + s))
    monkeypatch.setattr("pmbot.ledger.db.uuid", types.SimpleNamespace(uuid4=uuid4))
    return c


def hold(ledger: Ledger, ticker: str, side: str, price: float, contracts: float, mode="shadow", status="filled") -> None:
    decide(ledger, ticker, mode)
    ledger.insert("orders", {"client_order_id": f"pm-{ticker}", "decision_id": f"d-{ticker}", "ticker": ticker, "side": side, "price": price,
                             "contracts": 50, "mode": mode, "status": status, "created_ts": T0 - DAY, "expires_ts": T0 - DAY + 60, "updated_ts": T0 - DAY})
    ledger.insert("fills", {"id": f"f-{ticker}", "client_order_id": f"pm-{ticker}", "ticker": ticker, "side": side, "price": price,
                            "contracts": contracts, "fee": 0.0, "ts": T0 - DAY, "simulated": 1})


def decide(ledger: Ledger, ticker: str, mode="shadow") -> None:
    ledger.insert("decisions", {"id": f"d-{ticker}", "kind": "lp_quote", "ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0],
                                "created_ts": T0 - 20 * DAY, "mode": mode, "strategy": "lp", "action": "order"})


def bot(exchange: Exchange, clock, halted: str | None = "drawdown: test") -> Runner:
    clock.now, clock.ids = T0, 0
    ledger = Ledger(":memory:")
    ledger.insert_many("series", [{"ticker": m["event_ticker"].split("-")[0], "category": "Economics", "fee_type": "quadratic", "updated_ts": T0,
                                   "fee_multiplier": 1.0} for m in exchange.markets.values()])
    client = KalshiClient("https://fake.exchange", max_rps=1e9, transport=httpx.MockTransport(exchange.handler))
    catalog.pull_open_quotes(client, ledger)
    hold(ledger, A, "yes", 0.30, 50)
    hold(ledger, B, "no", 0.55, 20)
    hold(ledger, C, "yes", 0.35, 7, status="cancelled")
    decide(ledger, D)
    if halted:
        ledger.set_state("halted:shadow", halted)
    exchange.requests.clear()
    cfg = config.Config(copy.deepcopy(dict(SETTINGS)))
    return Runner(cfg, ledger=ledger, market_data=client, forecaster=object())


def pull_whole_catalogue(client, ledger, mode) -> set[str]:
    quotes = catalog.pull_open_quotes(client, ledger)
    by_ticker = {q.ticker: q for q in quotes}
    wanted = [q for c in candidates(quotes, SETTINGS.universe) for q in c.quotes]
    catalog.snapshot(ledger, wanted + [by_ticker[t] for t in catalog.watched(ledger, mode) if t in by_ticker])
    return set(by_ticker)


def books(runner: Runner) -> dict:
    out = {t: [tuple(r) for r in runner.ledger.query(f"SELECT * FROM {t} ORDER BY 1, 2")]
           for t in ("orders", "fills", "decisions", "risk_events", "kv", "equity_history", "lp_accruals", "lp_cancels", "lp_programs")}
    out["markets"] = [tuple(r) for r in runner.ledger.query(
        "SELECT * FROM markets WHERE ticker IN (SELECT ticker FROM decisions) ORDER BY ticker")]
    out["snapshots"] = [tuple(r) for r in runner.ledger.query(
        "SELECT * FROM snapshots WHERE ticker IN (SELECT ticker FROM orders) ORDER BY ticker, ts")]
    return out


VANISHES = {"vanishes": True}
SETTLED = {"status": "finalized", "settlement_ts": iso(T0 + 100)}
STORIES = {
    "keeps trading at a new price": ([{"yes_bid_dollars": "0.1000", "yes_ask_dollars": "0.1200"}], ("active", None, None)),
    "settles yes": ([{**SETTLED, "result": "yes"}], ("finalized", "yes", None)),
    "settles no": ([{**SETTLED, "result": "no"}], ("finalized", "no", None)),
    "is announced, then paid": ([{"status": "determined", "result": "yes"}, {}, SETTLED], ("finalized", "yes", None)),
    "is announced, disputed, amended, then paid": (
        [{"status": "determined", "result": "yes"}, {"status": "disputed"}, {"status": "amended", "result": "no"}, SETTLED], ("finalized", "no", None)),
    "settles between yes and no": ([{**SETTLED, "result": "scalar", "settlement_value_dollars": "0.2500"}], ("finalized", "scalar", 0.25)),
    "gets its scalar value late": ([{**SETTLED, "result": "scalar"}, {}, {"settlement_value_dollars": "0.6000"}], ("finalized", "scalar", 0.6)),
    "closes without a result": ([{"status": "closed"}], ("closed", None, None)),
    "is finalized without a result": ([{"status": "finalized"}], ("finalized", None, None)),
    "pauses and comes back": ([{"status": "inactive"}, {}, {"status": "active", "yes_bid_dollars": "0.2000", "yes_ask_dollars": "0.2200"}], ("inactive", None, None)),
    "is within the hour of its close": ([{"close_time": iso(T0 + 60)}], ("active", None, None)),
    "disappears": ([VANISHES], ("active", None, None)),
    "disappears and is found settled in the history": ([VANISHES, {**SETTLED, "result": "yes", "found_in_history": True}], ("finalized", "yes", None)),
}


def happen_to_a(exchange: Exchange, change: dict) -> None:
    if change is VANISHES:
        exchange.vanished = exchange.markets.pop(A)
    elif change.get("found_in_history"):
        exchange.history[A] = {**exchange.vanished, **change}
    elif A in exchange.markets:
        exchange.markets[A].update(change)


@pytest.mark.parametrize("shard", [0, 3])
@pytest.mark.parametrize("story", STORIES)
def test_a_halted_cycle_keeps_the_same_books_as_a_full_pull(clock, monkeypatch, story, shard):
    changes, ends = STORIES[story]

    def run() -> tuple[Runner, list]:
        exchange = Exchange()
        exchange.markets[A]["exchange_index"] = shard
        runner, seen = bot(exchange, clock), []
        for change in [{}, *changes, {}]:
            happen_to_a(exchange, change)
            stats = runner.cycle()
            seen.append(({k: stats[k] for k in ("fills", "settled", "halted")}, books(runner)))
            clock.now += 600
        return runner, seen

    short, short_seen = run()
    monkeypatch.setattr(catalog, "pull_followed", pull_whole_catalogue)
    _, whole_seen = run()
    assert short_seen == whole_seen
    status, result, value = short.ledger.one("SELECT status, result, settlement_value FROM markets WHERE ticker=?", [A])
    assert (status, result, value) == ends
    still_held = {p.ticker for p in account(short.ledger, "shadow", 0.0).open_positions}
    assert (A in still_held) == (result is None)
    first, last = short_seen[0][1], short_seen[-1][1]
    assert len(first["snapshots"]) == len([A, B, C]) and len(last["equity_history"]) == len(changes) + 2


def test_the_last_market_followed_is_settled_even_though_nothing_else_is_open(clock):
    exchange = Exchange()
    runner = bot(exchange, clock)
    for t in (A, B, C, D):
        exchange.markets[t].update(status="finalized", result="yes")
    assert runner.cycle()["settled"] == 4
    assert not account(runner.ledger, "shadow", 0.0).open_positions


def test_a_halted_cycle_makes_the_same_requests_however_large_the_catalogue(clock):
    asked = {}
    for others in (10, 500):
        exchange = Exchange(others)
        runner = bot(exchange, clock)
        stats = runner.cycle()
        asked[others] = [str(u) for u in exchange.requests]
        assert exchange.paths == ["/markets"]
        assert (stats["open_markets"], stats["candidate_events"]) == (len([A, B, C, D]), 0)
        assert [r["ticker"] for r in runner.ledger.query("SELECT DISTINCT ticker FROM snapshots ORDER BY 1")] == sorted([A, B, C])
    assert asked[10] == asked[500]


def test_a_halted_cycle_asks_for_a_hundred_markets_at_a_time_and_none_already_settled(clock):
    exchange = Exchange()
    runner = bot(exchange, clock)
    more = [f"MORE{i:04d}-1-M" for i in range(500)]
    exchange.markets.update({t: market(t) for t in more})
    runner.ledger.insert_many("markets", [{"ticker": t, "status": "active"} for t in more])
    for t in more:
        hold(runner.ledger, t, "yes", 0.10, 5)
    runner.cycle()
    assert exchange.paths == ["/markets"] * 6

    runner.ledger.execute("UPDATE markets SET status='finalized', result='no' WHERE ticker LIKE 'MORE%'")
    exchange.requests.clear()
    clock.now += 600
    runner.cycle()
    assert exchange.paths == ["/markets"]


@pytest.mark.parametrize("moment", ["asking for prices", "asking for results", "asking the history", "recording equity"])
def test_a_resume_typed_during_a_halted_cycle_waits_for_the_next_one(clock, moment):
    exchange = Exchange()
    runner = bot(exchange, clock)
    del exchange.markets[D]
    record_equity, cancels = runner.record_equity, []
    runner.broker.cancel_all = cancels.append
    requests_before = {"asking for prices": 1, "asking for results": 2, "asking the history": 3}
    if moment in requests_before:
        exchange.during = lambda n: runner.risk.resume() if n == requests_before[moment] else None
    else:
        runner.record_equity = lambda: (record_equity(), runner.risk.resume())
    before = books(runner)

    stats = runner.cycle(forecast=False)
    after = books(runner)
    assert runner.risk.halted is None and stats["halted"] == "drawdown: test"
    assert "lp_placed" not in stats and not cancels and "/events" not in exchange.paths
    assert (after["orders"], after["decisions"]) == (before["orders"], before["decisions"])

    exchange.during, runner.record_equity = (lambda n: None), record_equity
    exchange.requests.clear()
    clock.now += 600
    stats = runner.cycle(forecast=False)
    assert "halted" not in stats and stats["lp_placed"] == 1
    assert stats["open_markets"] == len(exchange.markets) and "/events" in exchange.paths


def test_a_halt_set_by_the_cycle_itself_still_ends_a_full_one(clock):
    exchange = Exchange()
    runner = bot(exchange, clock, halted=None)
    runner.cycle(forecast=False)
    assert len(runner.ledger.query("SELECT 1 FROM orders WHERE status='resting'")) == 1
    runner.ledger.set_state("peak_equity:shadow", 1e6)
    exchange.requests.clear()
    clock.now += 600
    stats = runner.cycle(forecast=False)
    assert stats["halted"].startswith("drawdown") and stats["open_markets"] == len(exchange.markets) and "/events" in exchange.paths
    assert not runner.ledger.query("SELECT 1 FROM orders WHERE status='resting'")
    exchange.requests.clear()
    clock.now += 600
    assert runner.cycle(forecast=False)["halted"] == stats["halted"] and "/events" not in exchange.paths


def test_the_first_cycle_after_a_resume_is_the_one_a_full_pull_would_have_led_to(clock, monkeypatch):
    listed, passing = "LISTED01-1-L", "PASSING1-1-Q"

    def run():
        exchange = Exchange()
        runner = bot(exchange, clock)
        runner.cycle(forecast=False)
        exchange.markets.update({listed: market(listed), passing: market(passing)})
        clock.now += 600
        runner.cycle(forecast=False)
        for t in (passing, B):
            exchange.markets[t].update(status="finalized", result="no")
        clock.now += 600
        runner.cycle(forecast=False)
        runner.risk.resume()
        clock.now += 600
        stats = runner.cycle(forecast=False)
        prices = [tuple(r) for r in runner.ledger.query("SELECT * FROM snapshots WHERE ts=? ORDER BY ticker", [clock.now])]
        return stats, prices, books(runner), {r["ticker"]: dict(r) for r in runner.ledger.query("SELECT * FROM markets")}

    stats, prices, ours, rows = run()
    monkeypatch.setattr(catalog, "pull_followed", pull_whole_catalogue)
    want_stats, want_prices, want, want_rows = run()
    assert stats == want_stats and stats["lp_placed"] == 1
    assert prices == want_prices and len(prices) > 30
    for table in ours.keys() - {"markets", "snapshots"}:
        assert ours[table] == want[table]

    prices_not_kept = [r for r in want["snapshots"] if r not in ours["snapshots"]]
    assert [r[0] for r in prices_not_kept] == [PAYS] * 3
    assert want_rows.keys() ^ rows.keys() == {passing}
    differing = {t: {k for k in r if r[k] != want_rows[t][k]} for t, r in rows.items() if r != want_rows[t]}
    assert differing == {listed: {"first_seen_ts", "updated_ts"}}


class Account(FakeExchange):
    def handler(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == f"{P}/portfolio/balance":
            self.requests.append((req.method, req.url.path))
            return httpx.Response(200, json={"balance_dollars": "100.0000"})
        return super().handler(req)


@pytest.fixture
def demo(clock):
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    exchange, orders = Exchange(), Account(key.public_key())
    signed = KalshiClient("https://fake.exchange", "key-1", pem, max_rps=1e9, transport=httpx.MockTransport(orders.handler))
    ledger = Ledger(":memory:")
    ledger.insert_many("markets", [{"ticker": t, "status": "active"} for t in (A, D)])
    hold(ledger, A, "yes", 0.30, 50, mode="demo")
    ledger.set_state("halted:demo", "daily loss: test")
    ledger.set_state("order_group:demo", "grp-1")
    public = KalshiClient("https://fake.exchange", max_rps=1e9, transport=httpx.MockTransport(exchange.handler))
    runner = Runner(config.load("config/demo.yaml"), ledger=ledger, market_data=public,
                    broker=KalshiBroker(ledger, signed, "demo"), forecaster=object())
    return exchange, orders, runner


def test_on_an_exchange_every_halted_cycle_still_cancels_checks_and_records(clock, demo):
    exchange, orders, runner = demo
    for n in range(1, 4):
        stats = runner.cycle()
        assert stats["halted"] == "daily loss: test" and stats["consistency"] == "consistent (0 resting)"
        assert orders.requests.count(("DELETE", f"{P}/portfolio/events/orders")) == n and orders.group_triggered
        assert runner.ledger.one("SELECT COUNT(*) AS n FROM equity_history WHERE mode='demo' AND credited IS NOT NULL")["n"] == n
        clock.now += 300
    assert exchange.paths == ["/markets"] * 3
    assert not runner.ledger.query("SELECT 1 FROM kv WHERE key LIKE 'peak_equity%' OR key LIKE 'day_open_equity%'")


def test_a_resume_during_a_halted_cycle_does_not_have_its_order_group_tripped_again(clock, demo):
    exchange, orders, runner = demo
    runner.cycle()
    assert orders.group_triggered
    clock.now += 300

    def resume(n):
        runner.risk.resume()
        orders.group_triggered = False

    exchange.during = resume
    assert runner.cycle()["halted"] == "daily loss: test"
    assert not orders.group_triggered and not orders.orders
    assert json.loads(runner.ledger.one("SELECT value FROM kv WHERE key='peak_equity:demo:v2'")["value"]) > 0


def test_an_order_that_filled_just_before_the_halt_is_valued_at_todays_price(clock, demo):
    exchange, orders, runner = demo
    runner.ledger.insert_many("series", [{"ticker": m["event_ticker"].split("-")[0], "category": "Economics", "fee_type": "quadratic", "updated_ts": T0,
                                          "fee_multiplier": 1.0} for m in exchange.markets.values()])
    runner.ledger.execute("DELETE FROM fills")
    runner.ledger.execute("DELETE FROM orders")
    runner.risk.resume()
    assert runner.cycle(forecast=False)["lp_placed"] == 2
    (order_id, order), = [(k, o) for k, o in orders.orders.items() if o["book_side"] == "bid"]
    contracts = float(order["initial_count_fp"])
    orders.execute(order_id, contracts)
    runner.risk.halt("by hand")
    runner.broker.cancel_all("by hand")
    exchange.markets[PAYS].update(yes_bid_dollars="0.2000", yes_ask_dollars="0.2200")
    clock.now += 300
    assert runner.cycle(forecast=False)["fills"] == 1
    point = runner.ledger.one("SELECT positions_value FROM equity_history WHERE mode='demo' ORDER BY ts DESC LIMIT 1")
    assert point["positions_value"] == pytest.approx(contracts * 0.21)
