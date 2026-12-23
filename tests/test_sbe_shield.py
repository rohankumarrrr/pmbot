from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot import lp
from pmbot.kalshi.async_exec import (
    ADVANCED_WRITE_CAPACITY,
    ADVANCED_WRITE_REFILL_PER_SEC,
    AsyncKalshiExecutor,
    BatchCancelItem,
    DEMO,
    DEMO_READ,
    FeeGuardViolation,
    HourlyOrderLimiter,
    OrderRateLimitError,
    OrderRequest,
    PROD,
    PROD_READ,
    WriteTokenBucket,
    is_zero_maker_fee,
)
from pmbot.kalshi.client import API_PREFIX, KalshiError
from pmbot.sbe_shield import (
    CancelAction,
    CloseAction,
    RealtimeAccrualTracker,
    RequoteAction,
    ShieldConfig,
    SnapshotBookView,
    ToxicFlowShield,
    TrackedQuote,
)


@dataclass
class FakeSnapshot:
    market_ticker: str
    clock: int
    yes_levels: list[tuple[float, float]]
    no_levels: list[tuple[float, float]]


@dataclass
class AltTickerSnapshot:
    ticker: str
    clock: int
    yes_levels: list[tuple[float, float]]
    no_levels: list[tuple[float, float]]


@dataclass
class FakeDelta:
    market_ticker: str
    clock: int
    price: float
    delta: float
    side: str
    client_order_id: str = ""


@dataclass
class FakeTrade:
    market_ticker: str
    count: float
    event_ts_ms: int
    yes_price: float
    taker_side: str
    is_block_trade: bool = False


@dataclass
class FakeFill:
    market_ticker: str
    client_order_id: str
    order_id: str
    yes_price: float
    count: float
    fee_cost: float
    post_position: float
    purchased_side: str


class MutableBook:
    def __init__(self, yes: list[tuple[float, float]], no: list[tuple[float, float]], *, tuple_best: bool = False):
        self._yes = {round(p, 4): float(s) for p, s in yes if s > 0}
        self._no = {round(p, 4): float(s) for p, s in no if s > 0}
        self._tuple_best = tuple_best

    def apply_delta(self, side: str, price: float, delta: float) -> None:
        levels = self._yes if side == "yes" else self._no
        key = round(price, 4)
        updated = levels.get(key, 0.0) + delta
        if updated <= 1e-9:
            levels.pop(key, None)
        else:
            levels[key] = updated

    def yes_levels(self) -> list[tuple[float, float]]:
        return sorted(self._yes.items(), key=lambda x: x[0], reverse=True)

    def no_levels(self) -> list[tuple[float, float]]:
        return sorted(self._no.items(), key=lambda x: x[0], reverse=True)

    def best_yes_bid(self) -> float | tuple[float, float] | None:
        levels = self.yes_levels()
        if not levels:
            return None
        return levels[0] if self._tuple_best else levels[0][0]

    def best_no_bid(self) -> float | tuple[float, float] | None:
        levels = self.no_levels()
        if not levels:
            return None
        return levels[0] if self._tuple_best else levels[0][0]

    def depth_at(self, side: str, price: float) -> float:
        levels = self._yes if side == "yes" else self._no
        return levels.get(round(price, 4), 0.0)

    def mid(self) -> float | None:
        yes = self.yes_levels()
        no = self.no_levels()
        if not yes or not no:
            return None
        return (yes[0][0] + (1.0 - no[0][0])) / 2.0


def make_program(
    ticker: str = "KXTEST-26DEC-A",
    reward_day: float = 100.0,
    target: float = 100.0,
    discount: float = 0.5,
    start_ts: float = 0.0,
    end_ts: float = 10_000.0,
) -> lp.Program:
    return lp.Program(
        ticker=ticker,
        series_ticker=ticker.split("-")[0],
        reward_day=reward_day,
        target=target,
        discount=discount,
        start_ts=start_ts,
        end_ts=end_ts,
    )


def make_quote(
    coid: str = "pm-1",
    oid: str = "ord-1",
    ticker: str = "KXTEST-26DEC-A",
    side: str = "yes",
    price: float = 0.50,
    contracts: float = 10.0,
    initial_queue_ahead: float = 100.0,
    placed_ts: float = 1000.0,
    closing: bool = False,
    family: str = "",
) -> TrackedQuote:
    return TrackedQuote(
        client_order_id=coid,
        exchange_order_id=oid,
        ticker=ticker,
        family=family,
        side=side,
        price=price,
        contracts=contracts,
        initial_queue_ahead=initial_queue_ahead,
        placed_ts=placed_ts,
        closing=closing,
    )


def test_shield_config_defaults_and_helpers():
    cfg = ShieldConfig()
    assert cfg.queue_drain_ratio == 0.60
    assert cfg.min_queue_ahead == 25.0
    assert cfg.sweep_depth_ratio == 0.40
    assert cfg.contagion_mid_move == 0.02
    assert cfg.contagion_cooldown_s == 60.0
    assert cfg.ref_requote_ticks == 1
    assert cfg.price_min == 0.15
    assert cfg.favorite_bonus_band == (0.50, 0.90)
    assert not cfg.meets_price_floor(0.14)
    assert cfg.meets_price_floor(0.15)
    assert cfg.meets_price_floor(0.05, closing=True)
    assert cfg.in_favorite_band(0.50)
    assert cfg.in_favorite_band(0.72)
    assert cfg.in_favorite_band(0.90)
    assert not cfg.in_favorite_band(0.49)
    assert not cfg.in_favorite_band(0.91)


def test_snapshot_accepts_both_ticker_attributes_and_tuple_best():
    shield = ToxicFlowShield()
    q = make_quote(ticker="KXTEST-26DEC-A", price=0.50, contracts=10.0)
    shield.register_quote(q)
    shield.set_program(make_program("KXTEST-26DEC-A", target=100.0))

    snap_alt = AltTickerSnapshot(
        ticker="KXTEST-26DEC-A",
        clock=1,
        yes_levels=[(0.50, 120.0)],
        no_levels=[(0.48, 120.0)],
    )
    assert shield.on_snapshot(snap_alt, now=1000.0) == []

    book_tuple = MutableBook(yes=[(0.50, 120.0)], no=[(0.50, 120.0)], tuple_best=True)
    snap_main = FakeSnapshot(
        market_ticker="KXTEST-26DEC-A",
        clock=2,
        yes_levels=book_tuple.yes_levels(),
        no_levels=book_tuple.no_levels(),
    )
    actions = shield.on_snapshot(snap_main, book=book_tuple, now=1001.0)
    assert len(actions) == 1
    assert isinstance(actions[0], CancelAction)
    assert actions[0].reason == "would_cross"


def test_queue_drain_cancel_at_and_ahead_of_level():
    shield = ToxicFlowShield()
    ticker = "KXTEST-26DEC-A"
    quote = make_quote(ticker=ticker, side="yes", price=0.50, contracts=10.0, initial_queue_ahead=100.0)
    shield.register_quote(quote)
    book = MutableBook(yes=[(0.51, 40.0), (0.50, 70.0), (0.49, 100.0)], no=[(0.47, 150.0)])

    book.apply_delta("yes", 0.49, -80.0)
    behind = shield.on_delta(FakeDelta(ticker, 1, 0.49, -80.0, "yes"), book, now=1001.0)
    assert behind == []

    book.apply_delta("yes", 0.51, -40.0)
    partial_drain = shield.on_delta(FakeDelta(ticker, 2, 0.51, -40.0, "yes"), book, now=1002.0)
    assert partial_drain == []

    book.apply_delta("yes", 0.50, -20.0)
    at_threshold = shield.on_delta(FakeDelta(ticker, 3, 0.50, -20.0, "yes"), book, now=1003.0)
    assert at_threshold == []

    book.apply_delta("yes", 0.50, -1.0)
    drained = shield.on_delta(FakeDelta(ticker, 4, 0.50, -1.0, "yes"), book, now=1004.0)
    assert len(drained) == 1
    assert isinstance(drained[0], CancelAction)
    assert drained[0].reason == "queue_drained"
    assert drained[0].client_order_id == quote.client_order_id
    assert pytest.approx(drained[0].detail["queue_ahead"]) == 39.0
    assert pytest.approx(drained[0].detail["threshold"]) == 40.0

    book.apply_delta("yes", 0.50, -5.0)
    duplicate = shield.on_delta(FakeDelta(ticker, 5, 0.50, -5.0, "yes"), book, now=1005.0)
    assert duplicate == []


def test_queue_drain_respects_min_queue_ahead_and_ignores_own_delta():
    shield = ToxicFlowShield()
    ticker = "KXTEST-26DEC-A"
    quote = make_quote(coid="pm-own", ticker=ticker, side="yes", price=0.50, contracts=10.0, initial_queue_ahead=40.0)
    shield.register_quote(quote)
    book = MutableBook(yes=[(0.50, 50.0)], no=[(0.48, 100.0)])

    book.apply_delta("yes", 0.50, -20.0)
    own_event = shield.on_delta(FakeDelta(ticker, 1, 0.50, -20.0, "yes", client_order_id="pm-own"), book, now=1001.0)
    assert own_event == []

    book.apply_delta("yes", 0.50, 6.0)
    add_event = shield.on_delta(FakeDelta(ticker, 2, 0.50, 6.0, "yes"), book, now=1002.0)
    assert add_event == []

    book.apply_delta("yes", 0.50, -1.0)
    still_ok = shield.on_delta(FakeDelta(ticker, 3, 0.50, -1.0, "yes"), book, now=1003.0)
    assert still_ok == []

    book.apply_delta("yes", 0.50, -1.0)
    below_floor = shield.on_delta(FakeDelta(ticker, 4, 0.50, -1.0, "yes"), book, now=1004.0)
    assert len(below_floor) == 1
    assert isinstance(below_floor[0], CancelAction)
    assert below_floor[0].reason == "queue_drained"
    assert pytest.approx(below_floor[0].detail["threshold"]) == 25.0


def test_queue_drain_shadow_mode_does_not_subtract_own_contracts():
    shield = ToxicFlowShield(in_book=False)
    ticker = "KXSHADOW-26DEC-A"
    quote = make_quote(ticker=ticker, side="yes", price=0.50, contracts=15.0, initial_queue_ahead=50.0)
    shield.register_quote(quote)
    book = MutableBook(yes=[(0.50, 50.0)], no=[(0.48, 100.0)])

    book.apply_delta("yes", 0.50, -25.0)
    assert shield.on_delta(FakeDelta(ticker, 1, 0.50, -25.0, "yes"), book, now=1001.0) == []

    book.apply_delta("yes", 0.50, -1.0)
    actions = shield.on_delta(FakeDelta(ticker, 2, 0.50, -1.0, "yes"), book, now=1002.0)
    assert len(actions) == 1
    assert isinstance(actions[0], CancelAction)
    assert actions[0].reason == "queue_drained"
    assert pytest.approx(actions[0].detail["queue_ahead"]) == 24.0


def test_sweep_cancel_yes_no_sides_through_and_block_trades():
    shield = ToxicFlowShield()
    ticker = "KXSWEEP-26DEC-A"
    yes_q = make_quote(coid="pm-yes", oid="ord-yes", ticker=ticker, side="yes", price=0.50, contracts=10.0)
    shield.register_quote(yes_q)
    book = MutableBook(yes=[(0.53, 100.0), (0.51, 100.0), (0.50, 100.0)], no=[(0.45, 100.0)])

    assert shield.on_trade(FakeTrade(ticker, 90.0, 1_000_000, 0.50, "no", is_block_trade=True), book) == []
    assert shield.on_trade(FakeTrade(ticker, 90.0, 1_001_000, 0.53, "no"), book) == []
    assert shield.on_trade(FakeTrade(ticker, 90.0, 1_002_000, 0.50, "yes"), book) == []
    assert shield.on_trade(FakeTrade(ticker, 35.0, 1_003_000, 0.51, "no"), book) == []

    actions = shield.on_trade(FakeTrade(ticker, 40.0, 1_004_000, 0.51, "no"), book)
    assert len(actions) == 1
    assert isinstance(actions[0], CancelAction)
    assert actions[0].reason == "sweep_detected"
    assert actions[0].client_order_id == "pm-yes"
    assert shield.is_ticker_cooling(ticker, now=1005.0)
    assert not shield.can_quote(ticker, 0.50, now=1005.0)
    assert shield.can_quote(ticker, 0.50, closing=True, now=1005.0)
    assert not shield.is_ticker_cooling(ticker, now=1004.0 + shield.config.sweep_cooldown_s)

    shield2 = ToxicFlowShield()
    no_q = make_quote(coid="pm-no", oid="ord-no", ticker=ticker, side="no", price=0.60, contracts=10.0)
    shield2.register_quote(no_q)
    no_book = MutableBook(yes=[(0.38, 100.0)], no=[(0.61, 100.0), (0.60, 100.0)])
    no_hit = shield2.on_trade(FakeTrade(ticker, 45.0, 2_000_000, 0.39, "yes"), no_book)
    assert len(no_hit) == 1
    assert isinstance(no_hit[0], CancelAction)
    assert no_hit[0].reason == "sweep_detected"

    shield3 = ToxicFlowShield()
    through_q = make_quote(coid="pm-thr", oid="ord-thr", ticker=ticker, side="yes", price=0.50, contracts=10.0)
    shield3.register_quote(through_q)
    through = shield3.on_trade(FakeTrade(ticker, 2.0, 3_000_000, 0.49, "no"), book)
    assert len(through) == 1
    assert isinstance(through[0], CancelAction)
    assert through[0].reason == "sweep_detected"
    assert through[0].detail["crossed_through"] is True


def test_sweep_uses_pre_delta_depth_when_delta_arrives_first():
    shield = ToxicFlowShield()
    ticker = "KXORDER-26DEC-A"
    quote = make_quote(ticker=ticker, side="yes", price=0.50, contracts=10.0, initial_queue_ahead=100.0)
    shield.register_quote(quote)
    book = MutableBook(yes=[(0.51, 100.0), (0.50, 110.0)], no=[(0.47, 100.0)])

    book.apply_delta("yes", 0.51, -30.0)
    assert shield.on_delta(FakeDelta(ticker, 1, 0.51, -30.0, "yes"), book, now=1000.0) == []
    small_trade = shield.on_trade(FakeTrade(ticker, 30.0, 1_000_050, 0.51, "no"), book)
    assert small_trade == []

    book.apply_delta("yes", 0.51, -35.0)
    assert shield.on_delta(FakeDelta(ticker, 2, 0.51, -35.0, "yes"), book, now=1002.0) == []
    big_trade = shield.on_trade(FakeTrade(ticker, 35.0, 1_002_050, 0.51, "no"), book)
    assert len(big_trade) == 1
    assert isinstance(big_trade[0], CancelAction)
    assert big_trade[0].reason == "sweep_detected"


def test_family_contagion_pulls_sibling_opening_keeps_closing_and_expires():
    shield = ToxicFlowShield()
    gas_a = "KXAAAGASCDAK-26NOV-T3.2"
    gas_b = "KXAAAGASCDTX-26NOV-T2.9"
    gas_c = "KXAAAGASCDCA-26NOV-T4.5"
    other = "KXINXY-26DEC-B6300"

    q_open_sib = make_quote(coid="pm-sib", oid="ord-sib", ticker=gas_b, side="yes", price=0.50, closing=False)
    q_close_sib = make_quote(coid="pm-close", oid="ord-close", ticker=gas_c, side="no", price=0.80, closing=True)
    q_other = make_quote(coid="pm-other", oid="ord-other", ticker=other, side="yes", price=0.50, closing=False)
    shield.register_quote(q_open_sib)
    shield.register_quote(q_close_sib)
    shield.register_quote(q_other)

    book_a = MutableBook(yes=[(0.49, 100.0)], no=[(0.49, 100.0)])
    assert shield.on_book_update(gas_a, book_a, now=1000.0) == []

    book_a_moved = MutableBook(yes=[(0.51, 100.0)], no=[(0.47, 100.0)])
    actions = shield.on_book_update(gas_a, book_a_moved, now=1015.0)
    assert len(actions) == 1
    assert isinstance(actions[0], CancelAction)
    assert actions[0].reason == "family_contagion"
    assert actions[0].client_order_id == "pm-sib"

    active_ids = {q.client_order_id for q in shield.active_quotes()}
    assert active_ids == {"pm-close", "pm-other"}
    assert shield.is_family_cooling(gas_b, now=1016.0)
    assert not shield.can_quote(gas_b, 0.50, now=1016.0)
    assert shield.can_quote(gas_c, 0.80, closing=True, now=1016.0)
    assert shield.can_quote(other, 0.50, now=1016.0)

    assert not shield.is_family_cooling(gas_b, now=1075.0)
    assert shield.can_quote(gas_b, 0.50, now=1075.0)

    book_c_cross = MutableBook(yes=[(0.20, 100.0)], no=[(0.80, 100.0)])
    cross_actions = shield.on_book_update(gas_c, book_c_cross, now=1020.0)
    assert len(cross_actions) == 1
    assert isinstance(cross_actions[0], CancelAction)
    assert cross_actions[0].reason == "would_cross"
    assert cross_actions[0].client_order_id == "pm-close"


def test_family_contagion_ignores_slow_drift_outside_30s_and_fires_on_sweep():
    shield = ToxicFlowShield()
    gas_a = "KXAAAGASCDAK-26NOV-T3.2"
    gas_b = "KXAAAGASCDTX-26NOV-T2.9"
    q_a = make_quote(coid="pm-a", oid="ord-a", ticker=gas_a, side="yes", price=0.50)
    q_b = make_quote(coid="pm-b", oid="ord-b", ticker=gas_b, side="yes", price=0.50)
    shield.register_quote(q_a)
    shield.register_quote(q_b)

    assert shield.on_book_update(gas_a, MutableBook(yes=[(0.49, 100.0)], no=[(0.49, 100.0)]), now=1000.0) == []
    assert shield.on_book_update(gas_a, MutableBook(yes=[(0.51, 100.0)], no=[(0.47, 100.0)]), now=1035.0) == []
    assert not shield.is_family_cooling(gas_b, now=1035.0)

    book_sweep = MutableBook(yes=[(0.50, 100.0)], no=[(0.48, 100.0)])
    sweep_actions = shield.on_trade(FakeTrade(gas_a, 50.0, 1_040_000, 0.50, "no"), book_sweep)
    reasons = {a.client_order_id: a.reason for a in sweep_actions if isinstance(a, CancelAction)}
    assert reasons == {"pm-a": "sweep_detected", "pm-b": "family_contagion"}
    assert shield.is_family_cooling(gas_b, now=1041.0)


def test_lip_monitor_share_zero_instant_requote_ref_drift_and_would_cross():
    cfg = ShieldConfig(ref_requote_ticks=2)
    shield = ToxicFlowShield(config=cfg)
    ticker = "KXLIP-26DEC-A"
    prog = make_program(ticker=ticker, reward_day=200.0, target=100.0, discount=0.5)
    shield.set_program(prog)

    q = make_quote(coid="pm-lip", oid="ord-lip", ticker=ticker, side="yes", price=0.50, contracts=10.0)
    shield.register_quote(q)

    book_share_zero = MutableBook(
        yes=[(0.51, 100.0), (0.50, 30.0)],
        no=[(0.47, 120.0)],
    )
    actions = shield.on_book_update(ticker, book_share_zero, now=1000.0)
    assert len(actions) == 1
    assert isinstance(actions[0], RequoteAction)
    assert actions[0].reason == "share_zero"
    assert actions[0].old_price == 0.50
    assert actions[0].new_price == 0.51
    assert actions[0].share == 0.0

    assert shield.on_book_update(ticker, book_share_zero, now=1001.0) == []

    book_further = MutableBook(
        yes=[(0.52, 100.0), (0.50, 30.0)],
        no=[(0.46, 120.0)],
    )
    actions2 = shield.on_book_update(ticker, book_further, now=1002.0)
    assert len(actions2) == 1
    assert isinstance(actions2[0], RequoteAction)
    assert actions2[0].new_price == 0.52

    shield2 = ToxicFlowShield(config=ShieldConfig(ref_requote_ticks=1))
    shield2.set_program(prog)
    q2 = make_quote(coid="pm-drift", oid="ord-drift", ticker=ticker, side="yes", price=0.50, contracts=10.0)
    shield2.register_quote(q2)
    book_drift = MutableBook(yes=[(0.51, 40.0), (0.50, 80.0)], no=[(0.47, 120.0)])
    drift_actions = shield2.on_book_update(ticker, book_drift, now=1000.0)
    assert len(drift_actions) == 1
    assert isinstance(drift_actions[0], RequoteAction)
    assert drift_actions[0].reason == "ref_moved"
    assert drift_actions[0].new_price == 0.51
    assert drift_actions[0].share > 0.0

    book_cross = MutableBook(yes=[(0.50, 120.0)], no=[(0.50, 120.0)])
    cross_actions = shield2.on_book_update(ticker, book_cross, now=1001.0)
    assert len(cross_actions) == 1
    assert isinstance(cross_actions[0], CancelAction)
    assert cross_actions[0].reason == "would_cross"


def test_lip_monitor_price_min_and_below_target():
    shield = ToxicFlowShield()
    ticker = "KXCHEAP-26DEC-A"
    prog = make_program(ticker=ticker, reward_day=100.0, target=100.0)
    shield.set_program(prog)

    q_open = make_quote(coid="pm-open", oid="ord-open", ticker=ticker, side="yes", price=0.16, contracts=10.0)
    q_close = make_quote(coid="pm-close", oid="ord-close", ticker=ticker, side="yes", price=0.08, contracts=10.0, closing=True)
    shield.register_quote(q_open)
    shield.register_quote(q_close)

    book_low_ref = MutableBook(yes=[(0.12, 120.0), (0.08, 30.0)], no=[(0.80, 120.0)])
    actions = shield.on_book_update(ticker, book_low_ref, now=1000.0)
    by_id = {a.client_order_id: a for a in actions}
    assert isinstance(by_id["pm-open"], CancelAction)
    assert by_id["pm-open"].reason == "below_price_min"
    assert isinstance(by_id["pm-close"], RequoteAction)
    assert by_id["pm-close"].new_price == 0.12

    book_thin = MutableBook(yes=[(0.08, 20.0)], no=[(0.80, 120.0)])
    thin_actions = shield.on_book_update(ticker, book_thin, now=1001.0)
    assert len(thin_actions) == 1
    assert isinstance(thin_actions[0], CancelAction)
    assert thin_actions[0].reason == "side_below_target"


def test_fill_to_close_trigger_partial_full_and_closing_fill():
    shield = ToxicFlowShield()
    ticker = "KXFILL-26DEC-A"
    q_open = make_quote(coid="pm-open", oid="ord-open", ticker=ticker, side="yes", price=0.45, contracts=20.0)
    shield.register_quote(q_open)

    partial = shield.on_fill(
        FakeFill(ticker, "pm-open", "ord-open", 0.45, 8.0, 0.0, 8.0, "yes"),
        now=1001.0,
    )
    assert len(partial) == 1
    assert isinstance(partial[0], CloseAction)
    assert partial[0].ticker == ticker
    assert partial[0].close_side == "no"
    assert partial[0].contracts == 8.0
    assert shield.active_quotes(ticker)[0].contracts == 12.0

    rest = shield.on_fill(
        FakeFill(ticker, "pm-open", "ord-open", 0.45, 12.0, 0.0, 20.0, "yes"),
        now=1002.0,
    )
    assert len(rest) == 1
    assert isinstance(rest[0], CloseAction)
    assert rest[0].close_side == "no"
    assert rest[0].contracts == 12.0
    assert shield.active_quotes(ticker) == []

    q_close = make_quote(coid="pm-close", oid="ord-close", ticker=ticker, side="no", price=0.54, contracts=20.0, closing=True)
    shield.register_quote(q_close)
    closed = shield.on_fill(
        FakeFill(ticker, "pm-close", "ord-close", 0.46, 20.0, 0.0, 0.0, "no"),
        now=1003.0,
    )
    assert closed == []
    assert shield.active_quotes(ticker) == []

    race_fill = shield.on_fill(
        FakeFill(ticker, "pm-untracked", "ord-race", 0.40, 5.0, 0.0, -5.0, "no"),
        now=1004.0,
    )
    assert len(race_fill) == 1
    assert isinstance(race_fill[0], CloseAction)
    assert race_fill[0].close_side == "yes"
    assert race_fill[0].contracts == 5.0


def test_realtime_accrual_tracker_exact_second_integration():
    tracker = RealtimeAccrualTracker(in_book=True)
    ticker = "KXACC-26DEC-A"
    prog = make_program(ticker=ticker, reward_day=864.0, target=100.0, discount=0.5, start_ts=1000.0, end_ts=1040.0)
    quote = make_quote(coid="pm-acc", ticker=ticker, side="yes", price=0.50, contracts=20.0)

    b1 = SnapshotBookView(yes_levels=[(0.50, 100.0)], no_levels=[(0.48, 100.0)])
    assert tracker.update(quote, b1, prog, 0.01, 1000.0) == 0.0
    assert pytest.approx(tracker.current_share("pm-acc")) == 0.20

    b2 = SnapshotBookView(yes_levels=[(0.51, 100.0), (0.50, 20.0)], no_levels=[(0.47, 100.0)])
    earned_1 = tracker.update(quote, b2, prog, 0.01, 1010.0)
    assert pytest.approx(earned_1, rel=1e-12) == 0.20 * (864.0 / 2.0) * (10.0 / 86400.0)
    assert tracker.current_share("pm-acc") == 0.0

    b3 = SnapshotBookView(yes_levels=[(0.50, 200.0)], no_levels=[(0.48, 50.0)])
    assert tracker.update(quote, b3, prog, 0.01, 1020.0) == 0.0
    assert tracker.current_share("pm-acc") == 0.0

    b4 = SnapshotBookView(yes_levels=[(0.50, 200.0)], no_levels=[(0.48, 120.0)])
    assert tracker.update(quote, b4, prog, 0.01, 1025.0) == 0.0
    assert pytest.approx(tracker.current_share("pm-acc")) == 0.10

    earned_end = tracker.close_quote("pm-acc", 1050.0)
    assert pytest.approx(earned_end, rel=1e-12) == 0.10 * (864.0 / 2.0) * (15.0 / 86400.0)
    expected_total = (0.20 * 10.0 + 0.10 * 15.0) * (864.0 / 2.0) / 86400.0
    assert pytest.approx(tracker.accrued_for_order("pm-acc"), rel=1e-12) == expected_total
    assert pytest.approx(tracker.accrued_for_ticker(ticker), rel=1e-12) == expected_total
    assert pytest.approx(tracker.total_accrued(), rel=1e-12) == expected_total
    assert tracker.flush("pm-acc", 1100.0) == 0.0


def _make_ed25519_keypair():
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return key.public_key(), pem


def test_async_exec_payloads_signatures_price_omitted_amend_and_batch_cancel():
    pub_key, pem = _make_ed25519_keypair()
    recorded: list[tuple[str, str, dict | None, dict[str, str]]] = []
    cancel_failures = {"count": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        ts = request.headers["KALSHI-ACCESS-TIMESTAMP"]
        sig = request.headers["KALSHI-ACCESS-SIGNATURE"]
        pub_key.verify(base64.b64decode(sig), f"{ts}{request.method}{request.url.path}".encode())
        body = json.loads(request.content.decode()) if request.content else None
        recorded.append((request.method, request.url.path, body, dict(request.headers)))

        if request.method == "POST" and request.url.path == f"{API_PREFIX}/portfolio/events/orders":
            return httpx.Response(201, json={"order_id": "ord-1", "client_order_id": body["client_order_id"]})
        if request.method == "POST" and request.url.path == f"{API_PREFIX}/portfolio/events/orders/batched":
            return httpx.Response(201, json={"orders": [{"order_id": f"b-{i}"} for i in range(len(body["orders"]))]})
        if request.method == "POST" and request.url.path.endswith("/amend"):
            if "price" in body and body["price"] == "0.0000":
                return httpx.Response(400, json={"error": {"code": "invalid_price"}})
            return httpx.Response(200, json={"order_id": request.url.path.split("/")[-2], "ts_ms": 1})
        if request.method == "DELETE" and request.url.path == f"{API_PREFIX}/portfolio/events/orders/batched":
            return httpx.Response(200, json={"orders": body["orders"]})
        if request.method == "DELETE" and request.url.path == f"{API_PREFIX}/portfolio/events/orders/ord-flaky":
            if cancel_failures["count"] > 0:
                cancel_failures["count"] -= 1
                return httpx.Response(503, json={"error": {"code": "service_unavailable"}})
            return httpx.Response(200, json={})
        if request.method == "DELETE" and request.url.path == f"{API_PREFIX}/portfolio/events/orders/ord-missing":
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        return httpx.Response(404, json={"error": {"code": "no_route"}})

    async def fake_sleep(_: float) -> None:
        return None

    async def scenario() -> None:
        async with AsyncKalshiExecutor(
            "https://mock.kalshi.local",
            "test-key-id",
            pem,
            subaccount=2,
            order_group_id="grp-1",
            transport=httpx.MockTransport(handler),
            sleeper=fake_sleep,
        ) as executor:
            req = OrderRequest.from_outcome_side("KXTEST-A", "no", 10, 0.62, "pm-c1", expiration_ts=1_800_000_000)
            created = await executor.create_order(req)
            assert created["order_id"] == "ord-1"

            batch_res = await executor.batch_create_orders([
                OrderRequest("KXTEST-A", "bid", 5, 0.40, "pm-b1"),
                OrderRequest("KXTEST-B", "ask", 8, 0.70, "pm-b2"),
            ])
            assert len(batch_res) == 1

            amended = await executor.extend_lease("ord-1", "KXTEST-A", "ask", 10.0, 0.38, 1_800_001_200)
            assert amended["order_id"] == "ord-1"

            repriced = await executor.amend_order("ord-1", "KXTEST-A", "ask", 10.0, price=0.39, expiration_ts=1_800_001_800)
            assert repriced["order_id"] == "ord-1"

            batch_cancel_res = await executor.batch_cancel_orders([
                BatchCancelItem(order_id="ord-1", market_ticker="KXTEST-A"),
                "ord-2",
            ])
            assert len(batch_cancel_res) == 1

            await executor.cancel_order("ord-flaky")
            assert await executor.cancel_order("ord-missing", ignore_not_found=True) is None

            with pytest.raises(KalshiError):
                await executor.cancel_order("ord-missing", ignore_not_found=False)

    asyncio.run(scenario())

    create_method, create_path, create_body, _ = recorded[0]
    assert (create_method, create_path) == ("POST", f"{API_PREFIX}/portfolio/events/orders")
    assert create_body == {
        "ticker": "KXTEST-A",
        "side": "ask",
        "count": "10.00",
        "price": "0.3800",
        "client_order_id": "pm-c1",
        "time_in_force": "good_till_canceled",
        "self_trade_prevention_type": "taker_at_cross",
        "post_only": True,
        "cancel_order_on_pause": True,
        "reduce_only": False,
        "expiration_time": 1_800_000_000,
        "order_group_id": "grp-1",
        "subaccount": 2,
    }

    batch_create_method, batch_create_path, batch_create_body, _ = recorded[1]
    assert (batch_create_method, batch_create_path) == ("POST", f"{API_PREFIX}/portfolio/events/orders/batched")
    assert len(batch_create_body["orders"]) == 2
    assert batch_create_body["orders"][0]["price"] == "0.4000"
    assert batch_create_body["orders"][1]["side"] == "ask"

    lease_method, lease_path, lease_body, _ = recorded[2]
    assert (lease_method, lease_path) == ("POST", f"{API_PREFIX}/portfolio/events/orders/ord-1/amend")
    assert lease_body == {
        "ticker": "KXTEST-A",
        "side": "ask",
        "count": "10.00",
        "price": "0.3800",
        "expiration_time": 1_800_001_200,
    }

    reprice_method, reprice_path, reprice_body, _ = recorded[3]
    assert (reprice_method, reprice_path) == ("POST", f"{API_PREFIX}/portfolio/events/orders/ord-1/amend")
    assert reprice_body["price"] == "0.3900"

    bc_method, bc_path, bc_body, _ = recorded[4]
    assert (bc_method, bc_path) == ("DELETE", f"{API_PREFIX}/portfolio/events/orders/batched")
    assert bc_body == {
        "orders": [
            {"order_id": "ord-1", "market_ticker": "KXTEST-A", "subaccount": 2},
            {"order_id": "ord-2", "subaccount": 2},
        ]
    }


def test_async_exec_rejects_invalid_zero_price_and_invalid_reduce_only():
    _, pem = _make_ed25519_keypair()

    with pytest.raises(ValueError):
        OrderRequest("KXTEST-A", "bid", 10, 0.0, "pm-bad")
    with pytest.raises(ValueError):
        OrderRequest("KXTEST-A", "bid", 10, 1.0, "pm-bad")
    with pytest.raises(ValueError):
        OrderRequest("KXTEST-A", "bid", 10, 0.50, "pm-bad", reduce_only=True)
    with pytest.raises(ValueError):
        BatchCancelItem()

    async def check_zero_amend() -> None:
        async with AsyncKalshiExecutor(
            "https://mock.kalshi.local",
            "test-key-id",
            pem,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
        ) as executor:
            with pytest.raises(ValueError):
                await executor.amend_order("ord-1", "KXTEST-A", "bid", 10.0, price=0.0, expiration_ts=1_800_000_000)

    asyncio.run(check_zero_amend())


def test_write_token_bucket_advanced_tier_burst_and_refill():
    now = {"t": 100.0}
    sleeps: list[float] = []

    async def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now["t"] += dt

    bucket = WriteTokenBucket(
        refill_per_sec=ADVANCED_WRITE_REFILL_PER_SEC,
        capacity=ADVANCED_WRITE_CAPACITY,
        tokens_per_write=10.0,
        clock=lambda: now["t"],
        sleeper=fake_sleep,
    )

    async def run() -> None:
        for _ in range(90):
            assert await bucket.acquire() == 0.0
        assert bucket.available() == pytest.approx(0.0, abs=1e-9)
        waited = await bucket.acquire()
        assert waited == pytest.approx(10.0 / 300.0, rel=1e-9)

        now["t"] += 1.0
        assert bucket.available() == pytest.approx(300.0, rel=1e-9)
        assert await bucket.acquire(cost=20.0) == 0.0
        assert bucket.available() == pytest.approx(280.0, rel=1e-9)

    asyncio.run(run())
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(10.0 / 300.0, rel=1e-9)


def test_hourly_order_guardrail_blocks_creates_but_never_cancels_or_amends():
    _, pem = _make_ed25519_keypair()
    wall = {"t": 1_700_000_000.0}
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"order_id": "ord-ok", "orders": []})

    async def run() -> None:
        limiter = HourlyOrderLimiter(max_orders_per_hour=3, wall_clock=lambda: wall["t"])
        async with AsyncKalshiExecutor(
            "https://mock.kalshi.local",
            "test-key-id",
            pem,
            hourly_limiter=limiter,
            transport=httpx.MockTransport(handler),
            wall_clock=lambda: wall["t"],
        ) as executor:
            await executor.create_order(OrderRequest("T-1", "bid", 5, 0.50, "c-1"))
            await executor.create_order(OrderRequest("T-1", "bid", 5, 0.50, "c-2"))

            with pytest.raises(OrderRateLimitError):
                await executor.batch_create_orders([
                    OrderRequest("T-1", "bid", 5, 0.50, "c-3"),
                    OrderRequest("T-1", "bid", 5, 0.50, "c-4"),
                ])
            assert limiter.used() == 2

            await executor.create_order(OrderRequest("T-1", "bid", 5, 0.50, "c-3"))
            assert limiter.remaining() == 0

            with pytest.raises(OrderRateLimitError):
                await executor.create_order(OrderRequest("T-1", "bid", 5, 0.50, "c-4"))

            await executor.cancel_order("ord-ok")
            await executor.batch_cancel_orders([BatchCancelItem(order_id="ord-ok", market_ticker="T-1")])
            await executor.extend_lease("ord-ok", "T-1", "bid", 5.0, 0.50, 1_700_001_200)

            wall["t"] += 3601.0
            assert limiter.remaining() == 3
            await executor.create_order(OrderRequest("T-1", "bid", 5, 0.50, "c-5"))

    asyncio.run(run())
    create_calls = [c for c in calls if c == ("POST", f"{API_PREFIX}/portfolio/events/orders")]
    assert len(create_calls) == 4
    assert ("DELETE", f"{API_PREFIX}/portfolio/events/orders/ord-ok") in calls
    assert ("DELETE", f"{API_PREFIX}/portfolio/events/orders/batched") in calls
    assert ("POST", f"{API_PREFIX}/portfolio/events/orders/ord-ok/amend") in calls


def test_unquoted_sibling_sweep_triggers_family_contagion_and_preserves_closing():
    shield = ToxicFlowShield()
    unquoted = "KXAAAGASCDNY-26NOV-T3.0"
    sib_open = "KXAAAGASCDTX-26NOV-T2.9"
    sib_close = "KXAAAGASCDCA-26NOV-T4.5"
    shield.register_quote(make_quote(coid="pm-open", oid="ord-open", ticker=sib_open, side="yes", price=0.50))
    shield.register_quote(make_quote(coid="pm-close", oid="ord-close", ticker=sib_close, side="no", price=0.80, closing=True))

    book_ny = MutableBook(yes=[(0.50, 100.0)], no=[(0.48, 100.0)])
    actions = shield.on_trade(FakeTrade(unquoted, 50.0, 2_000_000, 0.50, "no"), book_ny)
    assert len(actions) == 1
    assert isinstance(actions[0], CancelAction)
    assert actions[0].client_order_id == "pm-open"
    assert actions[0].reason == "family_contagion"
    assert [q.client_order_id for q in shield.active_quotes()] == ["pm-close"]


def test_shield_integrated_accrual_stops_on_cancel():
    shield = ToxicFlowShield()
    ticker = "KXACCINT-26DEC-A"
    prog = make_program(ticker=ticker, reward_day=864.0, target=100.0, discount=0.5, start_ts=0.0, end_ts=5000.0)
    shield.set_program(prog)
    q = make_quote(coid="pm-int", oid="ord-int", ticker=ticker, side="yes", price=0.50, contracts=20.0, initial_queue_ahead=100.0)
    shield.register_quote(q)

    book = MutableBook(yes=[(0.50, 120.0)], no=[(0.48, 120.0)])
    assert shield.on_book_update(ticker, book, now=1000.0) == []

    book.apply_delta("yes", 0.50, -65.0)
    actions = shield.on_delta(FakeDelta(ticker, 1, 0.50, -65.0, "yes"), book, now=1010.0)
    assert len(actions) == 1
    assert isinstance(actions[0], CancelAction)
    assert actions[0].reason == "queue_drained"

    expected = (20.0 / 120.0) * (864.0 / 2.0) * (10.0 / 86400.0)
    assert pytest.approx(shield.accrual.accrued_for_order("pm-int"), rel=1e-12) == expected
    assert shield.accrual.flush("pm-int", 1050.0) == 0.0
    assert pytest.approx(shield.accrual.total_accrued(), rel=1e-12) == expected


def test_async_exec_batch_chunking_token_cost_and_cancel_all():
    pub_key, pem = _make_ed25519_keypair()
    calls: list[tuple[str, str, dict | None, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ts = request.headers["KALSHI-ACCESS-TIMESTAMP"]
        sig = request.headers["KALSHI-ACCESS-SIGNATURE"]
        pub_key.verify(base64.b64decode(sig), f"{ts}{request.method}{request.url.path}".encode())
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, request.url.path, body, dict(request.url.params)))
        if request.method == "DELETE" and request.url.path == f"{API_PREFIX}/portfolio/events/orders":
            return httpx.Response(204)
        return httpx.Response(200, json={"orders": []})

    now = {"t": 0.0}
    bucket = WriteTokenBucket(
        refill_per_sec=ADVANCED_WRITE_REFILL_PER_SEC,
        capacity=ADVANCED_WRITE_CAPACITY,
        tokens_per_write=10.0,
        clock=lambda: now["t"],
    )

    async def run() -> None:
        async with AsyncKalshiExecutor(
            "https://mock.kalshi.local",
            "test-key-id",
            pem,
            subaccount=3,
            token_bucket=bucket,
            max_batch_create=2,
            max_batch_cancel=2,
            transport=httpx.MockTransport(handler),
        ) as executor:
            orders = [OrderRequest(f"T-{i}", "bid", 5, 0.50, f"c-{i}") for i in range(5)]
            res_create = await executor.batch_create_orders(orders)
            assert len(res_create) == 3
            assert bucket.available() == pytest.approx(850.0)

            res_cancel = await executor.batch_cancel_orders([f"o-{i}" for i in range(5)])
            assert len(res_cancel) == 3
            assert bucket.available() == pytest.approx(840.0)

            assert await executor.cancel_all() is None
            assert bucket.available() == pytest.approx(830.0)

    asyncio.run(run())
    create_sizes = [len(b["orders"]) for m, p, b, _ in calls if m == "POST" and p.endswith("/batched")]
    cancel_sizes = [len(b["orders"]) for m, p, b, _ in calls if m == "DELETE" and p.endswith("/batched")]
    assert create_sizes == [2, 2, 1]
    assert cancel_sizes == [2, 2, 1]
    cancel_all_call = [q for m, p, _, q in calls if m == "DELETE" and p == f"{API_PREFIX}/portfolio/events/orders"]
    assert cancel_all_call == [{"subaccount": "3"}]


def test_async_exec_cancel_all_is_never_retried():
    pub_key, pem = _make_ed25519_keypair()
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        ts = request.headers["KALSHI-ACCESS-TIMESTAMP"]
        sig = request.headers["KALSHI-ACCESS-SIGNATURE"]
        pub_key.verify(base64.b64decode(sig), f"{ts}{request.method}{request.url.path}".encode())
        attempts += 1
        return httpx.Response(429, json={"error": {"code": "too_many_requests"}})

    async def run() -> None:
        async with AsyncKalshiExecutor(
            "https://mock.kalshi.local",
            "test-key-id",
            pem,
            subaccount=2,
            transport=httpx.MockTransport(handler),
        ) as executor:
            with pytest.raises(KalshiError) as exc_info:
                await executor.cancel_all()
            assert exc_info.value.status == 429

    asyncio.run(run())
    assert attempts == 1


def test_async_exec_order_group_lifecycle():
    pub_key, pem = _make_ed25519_keypair()
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ts = request.headers["KALSHI-ACCESS-TIMESTAMP"]
        sig = request.headers["KALSHI-ACCESS-SIGNATURE"]
        pub_key.verify(base64.b64decode(sig), f"{ts}{request.method}{request.url.path}".encode())
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path.endswith("/create"):
            return httpx.Response(201, json={"order_group_id": "og-42"})
        if request.method == "DELETE" and request.url.path.endswith("/og-missing"):
            return httpx.Response(404, json={"error": "not_found"})
        return httpx.Response(204)

    async def run() -> None:
        async with AsyncKalshiExecutor(
            "https://mock.kalshi.local",
            "test-key-id",
            pem,
            subaccount=2,
            transport=httpx.MockTransport(handler),
        ) as executor:
            with pytest.raises(ValueError):
                await executor.create_order_group(0)
            created = await executor.create_order_group(50)
            assert created == {"order_group_id": "og-42"}
            created_s2 = await executor.create_order_group(25, exchange_index=2)
            assert created_s2 == {"order_group_id": "og-42"}
            assert await executor.trigger_order_group("og-42") is None
            assert await executor.reset_order_group("og-42") is None
            assert await executor.delete_order_group("og-42") is None
            assert await executor.delete_order_group("og-missing") is None

    asyncio.run(run())
    assert calls == [
        ("POST", f"{API_PREFIX}/portfolio/order_groups/create", {"contracts_limit": 50, "subaccount": 2}),
        ("POST", f"{API_PREFIX}/portfolio/order_groups/create", {"contracts_limit": 25, "subaccount": 2, "exchange_index": 2}),
        ("PUT", f"{API_PREFIX}/portfolio/order_groups/og-42/trigger", {}),
        ("PUT", f"{API_PREFIX}/portfolio/order_groups/og-42/reset", {}),
        ("DELETE", f"{API_PREFIX}/portfolio/order_groups/og-42", None),
        ("DELETE", f"{API_PREFIX}/portfolio/order_groups/og-missing", None),
    ]


def test_async_exec_maker_fee_guard_and_read_isolation():
    assert is_zero_maker_fee("quadratic", 1.0) is True
    assert is_zero_maker_fee("quadratic_with_maker_fees", 1.0) is False
    assert is_zero_maker_fee("flat", 1.0) is False
    assert is_zero_maker_fee("", 1.0) is False
    assert is_zero_maker_fee("unknown_future_type", 1.0) is False

    scheduled_payload = {
        "series_fee_change_arr": [
            {
                "series_ticker": "KXBTCD",
                "fee_type": "quadratic_with_maker_fees",
                "fee_multiplier": 1,
                "scheduled_ts": "2026-12-20T00:00:00Z",
            },
            {
                "series_ticker": "UNRELATED",
                "fee_type": "quadratic_with_maker_fees",
                "fee_multiplier": 1,
                "scheduled_ts": "2026-12-20T00:00:00Z",
            },
        ]
    }
    series_meta = {
        "KXBTCD": {"series": {"ticker": "KXBTCD", "fee_type": "quadratic", "fee_multiplier": 1}},
        "KXHIGHNY": {"series": {"ticker": "KXHIGHNY", "fee_type": "quadratic", "fee_multiplier": 1}},
        "KXBAD": {"series": {"ticker": "KXBAD", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert "KALSHI-ACCESS-KEY" not in request.headers
        if request.url.path == f"{API_PREFIX}/series/fee_changes":
            return httpx.Response(200, json=scheduled_payload)
        if request.url.path.startswith(f"{API_PREFIX}/series/"):
            ticker = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=series_meta[ticker])
        raise AssertionError(f"unexpected path {request.url.path}")

    bucket = WriteTokenBucket(capacity=900.0, tokens_per_write=10.0)

    async def run() -> None:
        async with AsyncKalshiExecutor(
            "https://mock.kalshi.local",
            token_bucket=bucket,
            transport=httpx.MockTransport(handler),
        ) as executor:
            # Clean series has 0 violations
            assert await executor.check_maker_fee_guard(["KXHIGHNY"]) == []
            # Catches both scheduled switch on KXBTCD and live maker-fee on KXBAD
            violations = await executor.check_maker_fee_guard(["KXBTCD", "KXHIGHNY", "KXBAD"])
            assert violations == [
                FeeGuardViolation(
                    series_ticker="KXBTCD",
                    source="scheduled_fee_change",
                    fee_type="quadratic_with_maker_fees",
                    fee_multiplier=1.0,
                    scheduled_ts="2026-12-20T00:00:00Z",
                ),
                FeeGuardViolation(
                    series_ticker="KXBAD",
                    source="current_series",
                    fee_type="quadratic_with_maker_fees",
                    fee_multiplier=1.0,
                    scheduled_ts=None,
                ),
            ]
            # Public reads must not burn write tokens
            assert bucket.available() == pytest.approx(900.0)

    asyncio.run(run())


def test_async_exec_routes_reads_to_dedicated_read_hosts_and_writes_to_trading_hosts():
    pub_key, pem = _make_ed25519_keypair()

    for base_url, expected_read_url in ((PROD, PROD_READ), (DEMO, DEMO_READ)):
        seen: list[tuple[str, str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, f"{request.url.scheme}://{request.url.host}", request.url.path))
            if "KALSHI-ACCESS-SIGNATURE" in request.headers:
                ts = request.headers["KALSHI-ACCESS-TIMESTAMP"]
                sig = request.headers["KALSHI-ACCESS-SIGNATURE"]
                pub_key.verify(base64.b64decode(sig), f"{ts}{request.method}{request.url.path}".encode())
            if request.method == "GET" and request.url.path == f"{API_PREFIX}/series/KXHIGHNY":
                return httpx.Response(200, json={"series": {"ticker": "KXHIGHNY", "fee_type": "quadratic"}})
            if request.method == "POST" and request.url.path == f"{API_PREFIX}/portfolio/order_groups/create":
                return httpx.Response(201, json={"order_group_id": "og-99"})
            return httpx.Response(404)

        async def run() -> None:
            async with AsyncKalshiExecutor(
                base_url,
                "test-key-id",
                pem,
                subaccount=2,
                transport=httpx.MockTransport(handler),
            ) as executor:
                assert executor.base_url == base_url
                assert executor.read_base_url == expected_read_url
                assert executor._read_http is not None
                meta = await executor.get_series("KXHIGHNY")
                assert meta["ticker"] == "KXHIGHNY"
                og = await executor.create_order_group(10)
                assert og["order_group_id"] == "og-99"
            assert executor._http.is_closed and executor._read_http.is_closed

        asyncio.run(run())
        assert seen == [
            ("GET", expected_read_url, f"{API_PREFIX}/series/KXHIGHNY"),
            ("POST", base_url, f"{API_PREFIX}/portfolio/order_groups/create"),
        ]


