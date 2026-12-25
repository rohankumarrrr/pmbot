from __future__ import annotations

import pytest

from pmbot import catalog
from pmbot.kalshi.client import KalshiError
from pmbot.ledger.db import Ledger
from test_catalog import market

HOUR = 3600
START = 1_800_000_000


class Exchange:
    def __init__(self):
        self.fee_types = {"S": "quadratic"}
        self.downloads = 0
        self.down = False

    def series_list(self, **_):
        self.downloads += 1
        if self.down:
            raise KalshiError(503, "unavailable", "/series")
        return [{"ticker": t, "title": t, "category": "Economics", "fee_type": fee, "fee_multiplier": 1.0}
                for t, fee in self.fee_types.items()]

    def events(self, **_):
        for series in ("S", "NEW"):
            yield {"event_ticker": f"{series}-E", "series_ticker": series, "title": series, "markets": [market(f"{series}-E-1")]}


@pytest.fixture
def clock(monkeypatch):
    time = [START]
    monkeypatch.setattr(catalog, "now", lambda: time[0])
    return time


def fee_types(exchange, ledger):
    return {q.series_ticker: q.fee_type for q in catalog.pull_open_quotes(exchange, ledger)}


def test_a_series_that_starts_charging_makers_is_known_a_day_later(clock):
    exchange, ledger = Exchange(), Ledger(":memory:")
    assert fee_types(exchange, ledger)["S"] == "quadratic"
    exchange.fee_types = {"S": "quadratic_with_maker_fees", "NEW": "quadratic_with_maker_fees"}
    clock[0] += 25 * HOUR
    assert fee_types(exchange, ledger) == {"S": "quadratic_with_maker_fees", "NEW": "quadratic_with_maker_fees"}
    stored = ledger.query("SELECT ticker, fee_type FROM series ORDER BY ticker")
    assert [(r["ticker"], r["fee_type"]) for r in stored] == [("NEW", "quadratic_with_maker_fees"), ("S", "quadratic_with_maker_fees")]


def test_the_series_table_is_downloaded_once_a_day(clock):
    exchange, ledger = Exchange(), Ledger(":memory:")
    for _ in range(48 * 12):
        catalog.pull_open_quotes(exchange, ledger)
        clock[0] += 300
    assert exchange.downloads == 2


def test_a_failed_download_keeps_the_stored_series_and_is_tried_again_an_hour_later(clock):
    exchange, ledger = Exchange(), Ledger(":memory:")
    exchange.fee_types["NEW"] = "quadratic_with_maker_fees"
    before = fee_types(exchange, ledger)
    clock[0] += 25 * HOUR
    exchange.down, exchange.downloads = True, 0
    for _ in range(12):
        assert fee_types(exchange, ledger) == before
        clock[0] += 300
    assert exchange.downloads == 1
    fee_types(exchange, ledger)
    assert exchange.downloads == 2


def test_a_first_download_that_fails_stops_the_cycle(clock):
    exchange = Exchange()
    exchange.down = True
    with pytest.raises(KalshiError):
        catalog.pull_open_quotes(exchange, Ledger(":memory:"))
