from __future__ import annotations

import pytest

from pmbot import config, lp
from pmbot.catalog import Quote
from pmbot.kalshi.sbe import OrderbookDelta, OrderbookSnapshot
from pmbot.orderbook import BookManager, OrderBook

UUID_STR = "11223344-5566-7788-99aa-bbccddeeff00"


def _snap(
    ticker: str = "T-1",
    yes: list[tuple[float, float]] | None = None,
    no: list[tuple[float, float]] | None = None,
    *,
    sid: int = 1,
    seq: int | None = 1,
    clock: int = 100,
) -> OrderbookSnapshot:
    return OrderbookSnapshot(
        sid=sid,
        seq=seq,
        sending_ts_ms=1_700_000_000_000,
        request_id=None,
        clock=clock,
        market_id=UUID_STR,
        market_ticker=ticker,
        yes_levels=yes if yes is not None else [],
        no_levels=no if no is not None else [],
    )


def _delta(
    side: str,
    price: float,
    delta: float,
    *,
    ticker: str = "T-1",
    sid: int = 1,
    seq: int | None = 2,
    clock: int = 101,
) -> OrderbookDelta:
    return OrderbookDelta(
        sid=sid,
        seq=seq,
        sending_ts_ms=1_700_000_000_010,
        request_id=None,
        clock=clock,
        market_id=UUID_STR,
        market_ticker=ticker,
        price=price,
        delta=delta,
        side=side,
        updated_ts_ms=1_700_000_000_009,
    )


def test_orderbook_snapshot_deltas_deletion_and_top_of_book():
    ob = OrderBook("T-1")
    assert ob.best_yes_bid() is None
    assert ob.best_no_bid() is None
    assert ob.best_yes_ask() is None
    assert ob.mid() is None
    assert ob.spread() is None

    ob.apply_snapshot(
        _snap(
            yes=[(0.38, 800.0), (0.40, 100.0), (0.39, 150.0)],
            no=[(0.54, 900.0), (0.55, 300.0)],
            clock=100,
        )
    )
    assert ob.clock == 100
    assert ob.yes == {3800: 80000, 3900: 15000, 4000: 10000}
    assert ob.no == {5400: 90000, 5500: 30000}
    assert ob.yes_levels() == [(0.40, 100.0), (0.39, 150.0), (0.38, 800.0)]
    assert ob.no_levels() == [(0.55, 300.0), (0.54, 900.0)]
    assert ob.best_yes_bid() == 0.40
    assert ob.best_no_bid() == 0.55
    assert ob.best_yes_ask() == 0.45
    assert ob.best_no_ask() == 0.60
    assert ob.mid() == 0.425
    assert ob.spread() == 0.05
    assert ob.depth_at("yes", 0.39) == 150.0
    assert ob.depth_at("yes", 0.41) == 0.0
    assert ob.queue_ahead("yes", 0.40) == 100.0
    assert ob.queue_ahead("yes", 0.39) == 250.0
    assert ob.queue_ahead("yes", 0.38) == 1050.0
    assert ob.queue_ahead("no", 0.54) == 1200.0

    ob.apply_delta(_delta("yes", 0.40, -100.0, clock=101))
    assert 4000 not in ob.yes
    assert ob.best_yes_bid() == 0.39

    ob.apply_delta(_delta("yes", 0.41, 25.5, clock=102))
    assert ob.best_yes_bid() == 0.41
    assert ob.depth_at("yes", 0.41) == 25.5

    ob.apply_delta(_delta("yes", 0.41, -30.0, clock=103))
    assert 4100 not in ob.yes
    assert ob.best_yes_bid() == 0.39

    ob.apply_delta(_delta("yes", 0.42, 500.0, clock=99))
    assert 4200 not in ob.yes
    assert ob.clock == 103

    with pytest.raises(ValueError):
        ob.depth_at("invalid", 0.50)


def test_orderbook_zero_floating_point_drift():
    ob = OrderBook("T-DRIFT")
    ob.apply_snapshot(_snap(ticker="T-DRIFT", yes=[(0.57, 0.0)], clock=1))
    assert ob.yes == {}

    clock = 2
    for _ in range(1000):
        ob.apply_delta(_delta("yes", 0.57, 0.10, ticker="T-DRIFT", clock=clock))
        ob.apply_delta(_delta("yes", 0.57, 0.20, ticker="T-DRIFT", clock=clock + 1))
        ob.apply_delta(_delta("yes", 0.57, -0.30, ticker="T-DRIFT", clock=clock + 2))
        clock += 3
    assert ob.yes == {}
    assert ob.depth_at("yes", 0.57) == 0.0

    for _ in range(500):
        ob.apply_delta(_delta("no", 0.43, 0.07, ticker="T-DRIFT", clock=clock))
        clock += 1
    assert ob.no == {4300: 3500}
    assert ob.depth_at("no", 0.43) == 35.0
    assert ob.best_yes_ask() == 0.57


def test_book_manager_sequence_gap_detection_and_sid_lifecycle():
    mgr = BookManager()
    assert mgr.apply(_snap(ticker="M-1", yes=[(0.50, 100.0)], sid=10, seq=1, clock=1)) is False
    assert mgr.expected_seq(10) == 2
    assert mgr.apply(_delta("yes", 0.50, 50.0, ticker="M-1", sid=10, seq=2, clock=2)) is False
    assert mgr.book("M-1").depth_at("yes", 0.50) == 150.0

    assert mgr.apply(_delta("yes", 0.50, 10.0, ticker="M-1", sid=10, seq=5, clock=5)) is True
    assert mgr.expected_seq(10) == 6
    assert mgr.apply(_delta("yes", 0.50, 5.0, ticker="M-1", sid=10, seq=6, clock=6)) is False

    depth_before_stale = mgr.book("M-1").depth_at("yes", 0.50)
    assert mgr.apply(_delta("yes", 0.50, 999.0, ticker="M-1", sid=10, seq=4, clock=7)) is True
    assert mgr.book("M-1").depth_at("yes", 0.50) == depth_before_stale
    assert mgr.expected_seq(10) == 7

    assert mgr.apply(_snap(ticker="M-2", yes=[(0.25, 40.0)], sid=20, seq=None, clock=1)) is False
    assert mgr.expected_seq(20) is None

    cleared = mgr.clear_sid(10)
    assert cleared == {"M-1"}
    assert mgr.get("M-1") is None
    assert mgr.expected_seq(10) is None
    assert mgr.get("M-2") is not None


def test_orderbook_compatibility_with_lp_score_side_and_plan_market():
    ob = OrderBook("T-1")
    ob.apply_snapshot(
        _snap(
            ticker="T-1",
            yes=[(0.37, 500.0), (0.38, 800.0), (0.39, 150.0), (0.40, 100.0)],
            no=[(0.54, 900.0), (0.55, 300.0)],
            clock=10,
        )
    )
    score = lp.score_side(ob.yes_levels(), target=1000, discount=0.5, tick=0.01)
    assert score.qualifies
    assert score.ref == 0.39
    assert score.score == pytest.approx(100 + 150 + 800 * 0.5)

    cfg = config.load("config/settings.yaml")
    prog = lp.Program("T-1", "S", 100.0, 1000, 0.5, 0, 10**10)
    q = Quote(
        ticker="T-1",
        event_ticker="T",
        series_ticker="S",
        category="Economics",
        fee_type="quadratic",
        fee_multiplier=1.0,
        title="",
        yes_sub_title="",
        mutually_exclusive=False,
        n_event_markets=1,
        yes_bid=ob.best_yes_bid(),
        yes_ask=ob.best_yes_ask(),
        yes_bid_size=ob.depth_at("yes", ob.best_yes_bid()),
        yes_ask_size=ob.depth_at("no", ob.best_no_bid()),
        last_price=0.42,
        volume=0,
        volume_24h=0,
        open_interest=0,
        open_ts=0,
        close_ts=10**10,
        expected_expiration_ts=None,
        can_close_early=False,
        rules="",
        price_ranges=[(0.0, 1.0, 0.01)],
        previous_price=0.42,
    )
    quotes = lp.plan_market(prog, q, ob.levels(), 50, cfg.lp, now=0)
    by_side = {sq.side: sq for sq in quotes}
    assert by_side["yes"].price == 0.39
    assert by_side["no"].price == 0.55
    assert by_side["yes"].reward_day == pytest.approx(100 * (50 / 700) / 2)
