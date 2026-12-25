"""The catalog pull: what it keeps in memory and what it writes to the ledger."""

import gc
import random
import tracemalloc

import pytest

from pmbot import catalog
from pmbot.ledger.db import Ledger


def market(ticker: str) -> dict:
    return {"ticker": ticker, "status": "active", "market_type": "binary", "title": f"Will {ticker} happen?",
            "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.45", "close_time": "2027-01-01T00:00:00Z",
            "rules_primary": f"Resolves YES if {ticker}.", "rules_secondary": "Source: the agency.",
            "price_ranges": [{"start": "0.01", "end": "0.99", "step": "0.01"}]}


class Exchange:
    def __init__(self, tickers):
        self.tickers = tickers

    def events(self, **_):
        yield {"event_ticker": "S-E1", "series_ticker": "S", "title": "Event", "markets": [market(t) for t in self.tickers]}

    def get(self, path, **params):
        return {"markets": [market(t) for t in params["tickers"].split(",")]}


SERIES = {"S": {"category": "Economics", "fee_type": "quadratic", "fee_multiplier": 1.0}}


def test_pull_writes_each_market_once_and_keeps_rules_out_of_memory():
    ledger = Ledger(":memory:")
    quotes = catalog.pull_open_quotes(Exchange(["S-E1-A", "S-E1-B"]), ledger, SERIES)
    assert [q.ticker for q in quotes] == ["S-E1-A", "S-E1-B"] and quotes[0].yes_bid == 0.40
    assert quotes[0].rules == ""                                   # rules text is in the ledger, not on 200,000 quotes
    assert quotes[0].price_ranges is quotes[1].price_ranges        # identical tick tables are shared
    stored = ledger.one("SELECT rules_primary, first_seen_ts FROM markets WHERE ticker='S-E1-A'")
    assert stored["rules_primary"] == "Resolves YES if S-E1-A."

    ledger.execute("UPDATE markets SET first_seen_ts=1 WHERE ticker='S-E1-A'")
    quotes = catalog.pull_open_quotes(Exchange(["S-E1-A", "S-E1-B", "S-E1-C"]), ledger, SERIES)   # one new listing
    assert len(quotes) == 3
    assert ledger.one("SELECT COUNT(*) AS n FROM markets")["n"] == 3
    assert ledger.one("SELECT first_seen_ts FROM markets WHERE ticker='S-E1-A'")["first_seen_ts"] == 1   # not rewritten
    assert ledger.one("SELECT COUNT(*) AS n FROM events")["n"] == 1


class Listing:
    def __init__(self, tickers_by_event, fails_after_last_page=False):
        self.tickers_by_event, self.fails = tickers_by_event, fails_after_last_page

    def events(self, **_):
        for event, tickers in self.tickers_by_event:
            yield {"event_ticker": event, "series_ticker": "S", "title": f"{event} with {len(tickers)}",
                   "markets": [{**market(t), "title": f"{t} among {len(tickers)}"} for t in tickers]}
        if self.fails:
            raise ConnectionError("page lost")


class CountingLedger(Ledger):
    def __init__(self, path=":memory:"):
        super().__init__(path)
        self.rows_sent = {}

    def insert_many(self, table, rows, replace=False):
        self.rows_sent[table] = self.rows_sent.get(table, 0) + len(rows)
        super().insert_many(table, rows, replace)


def test_first_sightings_survive_markets_that_vanish_return_and_repeat_and_pulls_that_fail(monkeypatch):
    rng, clock, first_events, first_markets = random.Random(7), [1000], {}, {}
    monkeypatch.setattr(catalog, "now", lambda: clock[0])
    ledger = Ledger(":memory:")
    for _ in range(60):
        clock[0] += 300
        listing = [(f"S-E{e}", [f"S-E{e}-{m}" for m in range(6) if rng.random() < 0.6]) for e in rng.sample(range(30), 20)]
        first_event, first_tickers = listing[0]
        listing.append((first_event, [*first_tickers, "S-LATE"]))
        if rng.random() < 0.2:
            with pytest.raises(ConnectionError):
                catalog.pull_open_quotes(Listing(listing, fails_after_last_page=True), ledger, SERIES)
        else:
            catalog.pull_open_quotes(Listing(listing), ledger, SERIES)
            for event, tickers in listing:
                for t in tickers:
                    first_events.setdefault(event, (event, f"{event} with {len(tickers)}", clock[0]))
                    first_markets.setdefault(t, (t, event, f"{t} among {len(tickers)}", clock[0], clock[0]))
        assert [tuple(r) for r in ledger.query("SELECT event_ticker, title, first_seen_ts FROM events ORDER BY rowid")] == list(first_events.values())
        assert [tuple(r) for r in ledger.query("SELECT ticker, event_ticker, title, first_seen_ts, updated_ts FROM markets ORDER BY rowid")] == list(first_markets.values())
    assert len(first_markets) > 150


def test_a_pull_that_fails_part_way_neither_loses_nor_forgets_markets():
    ledger, one_full_batch = CountingLedger(), [f"S-E2-{i}" for i in range(2000)]
    catalog.pull_open_quotes(Listing([("S-E1", ["S-E1-A"])]), ledger, SERIES)
    listing = [("S-E1", ["S-E1-A"]), ("S-E2", one_full_batch), ("S-E3", ["S-E3-UNWRITTEN"])]
    with pytest.raises(ConnectionError):
        catalog.pull_open_quotes(Listing(listing, fails_after_last_page=True), ledger, SERIES)
    assert ledger.one("SELECT COUNT(*) AS n FROM markets")["n"] == 2001
    ledger.execute("UPDATE markets SET first_seen_ts=1")
    ledger.rows_sent.clear()
    catalog.pull_open_quotes(Listing(listing), ledger, SERIES)
    assert [r["ticker"] for r in ledger.query("SELECT ticker FROM markets WHERE first_seen_ts != 1")] == ["S-E3-UNWRITTEN"]
    assert ledger.one("SELECT COUNT(*) AS n FROM markets")["n"] == 2002
    assert ledger.rows_sent["markets"] == 2001


def test_only_markets_missing_from_the_last_pull_are_sent_to_the_ledger():
    ledger, tickers = CountingLedger(), [f"S-E1-{i}" for i in range(50)]
    catalog.pull_open_quotes(Listing([("S-E1", tickers)]), ledger, SERIES)
    ledger.rows_sent.clear()
    catalog.pull_open_quotes(Listing([("S-E1", tickers), ("S-E2", ["S-E2-A"]), ("S-NO-OPEN-MARKET", [])]), ledger, SERIES)
    assert ledger.rows_sent == {"events": 1, "markets": 1}


def test_memory_held_between_pulls_does_not_grow_with_the_ledger():
    def bytes_held_after_a_restart(old_markets):
        ledger = Ledger(":memory:")
        ledger.insert_many("markets", [{"ticker": f"OLD-E{i}-A", "event_ticker": f"OLD-E{i}"} for i in range(old_markets)])
        ledger.insert_many("events", [{"event_ticker": f"OLD-E{i}"} for i in range(old_markets)])
        exchange = Listing([("S-E1", ["S-E1-A", "S-E1-B"])])
        catalog.pull_open_quotes(exchange, ledger, SERIES)
        gc.collect()
        tracemalloc.start()
        try:
            del ledger._last_complete_pull
            catalog.pull_open_quotes(exchange, ledger, SERIES)
            gc.collect()
            return tracemalloc.get_traced_memory()[0]
        finally:
            tracemalloc.stop()

    assert bytes_held_after_a_restart(old_markets=20_000) < bytes_held_after_a_restart(old_markets=0) + 100_000


def test_rules_are_fetched_for_the_markets_being_forecast():
    exchange = Exchange(["S-E1-A"])
    quotes = catalog.pull_open_quotes(exchange, Ledger(":memory:"), SERIES)
    catalog.attach_rules(exchange, quotes)
    assert quotes[0].rules == "Resolves YES if S-E1-A.\n\nSource: the agency."


def test_day_ago_price_falls_back_to_that_days_book_when_nothing_traded():
    assert catalog.day_ago_price({"previous_price_dollars": "0.3100", "previous_yes_bid_dollars": "0.5000", "previous_yes_ask_dollars": "0.9500"}) == 0.31
    assert catalog.day_ago_price({"previous_price_dollars": "0.0000", "previous_yes_bid_dollars": "0.5000", "previous_yes_ask_dollars": "0.9500"}) == 0.725
    assert catalog.day_ago_price({"previous_price_dollars": "0.0000", "previous_yes_bid_dollars": "0.0000", "previous_yes_ask_dollars": "0.9900"}) == 0.0   # no book either


def test_a_market_that_fell_from_its_day_ago_book_counts_as_moving():
    from pmbot import config, lp
    cfg, now = config.load("config/settings.yaml"), 1_000_000
    m = {**market("S-E1-A"), "yes_bid_dollars": "0.29", "yes_ask_dollars": "0.50", "close_time": "2027-01-01T00:00:00Z",
         "previous_price_dollars": "0.0000", "previous_yes_bid_dollars": "0.5000", "previous_yes_ask_dollars": "0.9500"}

    class One(Exchange):
        def events(self, **_):
            yield {"event_ticker": "S-E1", "series_ticker": "S", "title": "Event", "markets": [m]}

    (q,) = catalog.pull_open_quotes(One([]), Ledger(":memory:"), SERIES)
    prog = lp.Program("S-E1-A", "S", 10.0, 1000, 0.5, 0, now + 30 * 86400)
    assert "price_moving" in lp.market_reasons(prog, q, cfg.lp, now)


def test_a_market_settled_before_its_listed_close_is_still_picked_up():
    """Kalshi settles a market once its outcome is known, which can be a week before the listed close."""
    class Settled(Exchange):
        def get(self, path, **params):
            return {"markets": [{**market(t), "status": "finalized", "result": "no"} for t in params["tickers"].split(",")]}

    ledger = Ledger(":memory:")
    catalog.pull_open_quotes(Exchange(["S-E1-A", "S-E1-B", "S-E1-C"]), ledger, SERIES)     # all close in 2027
    ledger.insert_many("decisions", [{"id": f"d-{t}", "kind": "lp", "ticker": t, "event_ticker": "S-E1", "created_ts": 1,
                                      "mode": "live", "action": "quote"} for t in ("S-E1-A", "S-E1-B")])
    stamp = 1_790_000_000                                                                  # long before that close
    assert catalog.unsettled(ledger, {"S-E1-A", "S-E1-B", "S-E1-C"}, stamp) == []          # both still trading
    assert catalog.unsettled(ledger, {"S-E1-A", "S-E1-C"}, stamp) == ["S-E1-B"]            # B has left the open catalogue
    assert catalog.unsettled(ledger, set(), stamp) == []                                   # no catalogue: close date only

    assert catalog.sync_settlements(Settled([]), ledger, ["S-E1-B"]) == 1
    assert ledger.one("SELECT result FROM markets WHERE ticker='S-E1-B'")["result"] == "no"
    assert catalog.unsettled(ledger, {"S-E1-A", "S-E1-C"}, stamp) == []                    # and it is not asked for again


def test_a_scalar_result_is_stored_with_its_settlement_value():
    class Scalar(Exchange):
        def get(self, path, **params):
            return {"markets": [{**market(t), "status": "finalized", "result": "scalar", "settlement_value_dollars": "0.2500"}
                                for t in params["tickers"].split(",")]}

    ledger = Ledger(":memory:")
    catalog.pull_open_quotes(Exchange(["S-E1-A"]), ledger, SERIES)
    ledger.execute("UPDATE markets SET result='scalar', status='finalized' WHERE ticker='S-E1-A'")   # recorded before the value was kept
    assert catalog.sync_settlements(Scalar([]), ledger, ["S-E1-A"]) == 1
    row = ledger.one("SELECT result, settlement_value FROM markets WHERE ticker='S-E1-A'")
    assert (row["result"], row["settlement_value"]) == ("scalar", 0.25)
    assert catalog.sync_settlements(Scalar([]), ledger, ["S-E1-A"]) == 0                             # nothing new the second time


def test_a_position_left_by_a_cancelled_order_is_still_priced():
    """An order that filled in part and was then cancelled ends as 'cancelled'; what it bought must stay watched."""
    ledger = Ledger(":memory:")
    catalog.pull_open_quotes(Exchange(["S-E1-A", "S-E1-B", "S-E1-C"]), ledger, SERIES)
    ledger.insert_many("orders", [
        {"client_order_id": "o-a", "ticker": "S-E1-A", "side": "yes", "price": 0.12, "contracts": 41, "mode": "live", "status": "cancelled"},
        {"client_order_id": "o-b", "ticker": "S-E1-B", "side": "yes", "price": 0.12, "contracts": 41, "mode": "live", "status": "cancelled"},
        {"client_order_id": "o-c", "ticker": "S-E1-C", "side": "yes", "price": 0.12, "contracts": 41, "mode": "live", "status": "resting"},
    ])
    ledger.insert_many("fills", [{"id": "f-a", "client_order_id": "o-a", "ticker": "S-E1-A", "side": "yes", "price": 0.12,
                                  "contracts": 18.16, "fee": 0.0, "ts": 1, "simulated": 0}])
    assert sorted(catalog.watched(ledger, "live")) == ["S-E1-A", "S-E1-C"]      # A is held, C is resting, B is neither
    assert catalog.watched(ledger, "shadow") == []                              # another mode's book is not ours

    ledger.execute("UPDATE markets SET result='no' WHERE ticker='S-E1-A'")
    assert catalog.watched(ledger, "live") == ["S-E1-C"]                        # settled: nothing left to price
