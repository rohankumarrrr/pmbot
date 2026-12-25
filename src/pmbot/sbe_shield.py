from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

from . import lp

DAY_SECONDS = 86400.0
EPS = 1e-9
Levels = list[tuple[float, float]]


@runtime_checkable
class OrderbookSnapshotLike(Protocol):
    clock: int
    yes_levels: Levels
    no_levels: Levels


@runtime_checkable
class OrderbookDeltaLike(Protocol):
    market_ticker: str
    clock: int
    price: float
    delta: float
    side: str
    client_order_id: str


@runtime_checkable
class TradeEventLike(Protocol):
    market_ticker: str
    count: float
    event_ts_ms: int
    yes_price: float
    taker_side: str
    is_block_trade: bool


@runtime_checkable
class FillEventLike(Protocol):
    market_ticker: str
    client_order_id: str
    order_id: str
    yes_price: float
    count: float
    fee_cost: float
    post_position: float
    purchased_side: str


@runtime_checkable
class OrderbookView(Protocol):
    def yes_levels(self) -> Levels: ...
    def no_levels(self) -> Levels: ...
    def best_yes_bid(self) -> float | tuple[float, float] | None: ...
    def best_no_bid(self) -> float | tuple[float, float] | None: ...
    def depth_at(self, side: str, price: float) -> float: ...
    def mid(self) -> float | None: ...


class SnapshotBookView:
    def __init__(self, yes_levels: Levels, no_levels: Levels):
        self._yes = _sorted_levels(yes_levels)
        self._no = _sorted_levels(no_levels)

    def yes_levels(self) -> Levels:
        return list(self._yes)

    def no_levels(self) -> Levels:
        return list(self._no)

    def best_yes_bid(self) -> float | None:
        return self._yes[0][0] if self._yes else None

    def best_no_bid(self) -> float | None:
        return self._no[0][0] if self._no else None

    def depth_at(self, side: str, price: float) -> float:
        levels = self._yes if side == "yes" else self._no
        return sum(size for p, size in levels if abs(p - price) < EPS)

    def mid(self) -> float | None:
        best_yes = self.best_yes_bid()
        best_no = self.best_no_bid()
        if best_yes is None or best_no is None:
            return None
        return (best_yes + (1.0 - best_no)) / 2.0


@dataclass(frozen=True)
class ShieldConfig:
    queue_drain_ratio: float = 0.60
    min_queue_ahead: float = 25.0
    sweep_depth_ratio: float = 0.40
    contagion_mid_move: float = 0.02
    contagion_cooldown_s: float = 60.0
    ref_requote_ticks: int = 1
    price_min: float = 0.15
    favorite_bonus_band: tuple[float, float] = (0.50, 0.90)
    sweep_cooldown_s: float = 15.0
    mid_window_s: float = 30.0
    family_prefix_len: int = 8
    default_tick: float = 0.01

    def meets_price_floor(self, price: float, closing: bool = False) -> bool:
        return closing or price >= self.price_min - EPS

    def in_favorite_band(self, price: float) -> bool:
        lo, hi = self.favorite_bonus_band
        return lo - EPS <= price <= hi + EPS


@dataclass
class TrackedQuote:
    client_order_id: str
    exchange_order_id: str
    ticker: str
    family: str
    side: str
    price: float
    contracts: float
    initial_queue_ahead: float
    placed_ts: float
    closing: bool = False
    filled: float = 0.0

    @property
    def resting(self) -> float:
        return max(0.0, self.contracts - self.filled)


@dataclass(frozen=True)
class CancelAction:
    client_order_id: str
    exchange_order_id: str
    ticker: str
    side: str
    reason: str
    price: float = 0.0
    contracts: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RequoteAction:
    client_order_id: str
    exchange_order_id: str
    ticker: str
    side: str
    old_price: float
    new_price: float
    contracts: float
    reason: str
    closing: bool = False
    share: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CloseAction:
    ticker: str
    close_side: str
    contracts: float
    source_client_order_id: str = ""
    source_order_id: str = ""
    fill_price: float = 0.0
    post_position: float = 0.0


ShieldAction = CancelAction | RequoteAction | CloseAction


def _sorted_levels(levels: Levels) -> Levels:
    filtered = [(float(p), float(s)) for p, s in levels if s > 0.0]
    if len(filtered) > 1 and any(filtered[i][0] < filtered[i + 1][0] for i in range(len(filtered) - 1)):
        filtered.sort(key=lambda item: item[0], reverse=True)
    return filtered


def _level_price(value: float | tuple[float, float] | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, tuple):
        return float(value[0])
    return float(value)


def _snapshot_ticker(snapshot: Any) -> str:
    ticker = getattr(snapshot, "market_ticker", None)
    if ticker:
        return str(ticker)
    return str(getattr(snapshot, "ticker", ""))


def _queue_ahead(levels: Levels, price: float, own_contracts: float, in_book: bool) -> float:
    total = sum(size for level_price, size in levels if level_price >= price - EPS)
    own = own_contracts if in_book else 0.0
    return max(0.0, total - own)


def _effective_interval(t0: float, t1: float, start_ts: float, end_ts: float) -> float:
    if t1 <= t0:
        return 0.0
    eff_start = max(t0, start_ts)
    eff_end = min(t1, end_ts)
    return max(0.0, eff_end - eff_start)


@dataclass
class _AccrualState:
    ticker: str
    reward_day: float
    start_ts: float
    end_ts: float
    last_ts: float
    last_share: float


class RealtimeAccrualTracker:
    def __init__(self, *, in_book: bool = True):
        self._in_book = in_book
        self._active: dict[str, _AccrualState] = {}
        self._by_order: dict[str, float] = {}
        self._by_ticker: dict[str, float] = {}

    def update(
        self,
        quote: TrackedQuote,
        book: OrderbookView,
        program: lp.Program,
        tick: float,
        ts: float,
        *,
        in_book: bool | None = None,
    ) -> float:
        use_in_book = self._in_book if in_book is None else in_book
        earned = self._integrate_until(quote.client_order_id, ts)
        yes = _sorted_levels(book.yes_levels())
        no = _sorted_levels(book.no_levels())
        mine, other = (yes, no) if quote.side == "yes" else (no, yes)
        mine_scored = mine if use_in_book else lp.with_order(mine, quote.price, quote.resting)
        both_qualify = (
            quote.resting > 0.0
            and lp.score_side(mine_scored, program.target, program.discount, tick).qualifies
            and lp.score_side(other, program.target, program.discount, tick).qualifies
        )
        new_share = (
            lp.my_share(mine, program.target, program.discount, tick, quote.price, quote.resting, use_in_book)
            if both_qualify
            else 0.0
        )
        self._active[quote.client_order_id] = _AccrualState(
            ticker=quote.ticker,
            reward_day=program.reward_day,
            start_ts=program.start_ts,
            end_ts=program.end_ts,
            last_ts=ts,
            last_share=new_share,
        )
        return earned

    def flush(self, client_order_id: str, ts: float) -> float:
        return self._integrate_until(client_order_id, ts)

    def close_quote(self, client_order_id: str, ts: float) -> float:
        earned = self._integrate_until(client_order_id, ts)
        self._active.pop(client_order_id, None)
        return earned

    def current_share(self, client_order_id: str) -> float:
        state = self._active.get(client_order_id)
        return state.last_share if state else 0.0

    def accrued_for_order(self, client_order_id: str) -> float:
        return self._by_order.get(client_order_id, 0.0)

    def accrued_for_ticker(self, ticker: str) -> float:
        return self._by_ticker.get(ticker, 0.0)

    def total_accrued(self) -> float:
        return sum(self._by_ticker.values())

    def snapshots_by_ticker(self) -> dict[str, float]:
        return dict(self._by_ticker)

    def _integrate_until(self, client_order_id: str, ts: float) -> float:
        state = self._active.get(client_order_id)
        if state is None:
            return 0.0
        dt = _effective_interval(state.last_ts, ts, state.start_ts, state.end_ts)
        earned = 0.0
        if dt > 0.0 and state.last_share > 0.0:
            earned = state.last_share * (state.reward_day / 2.0) * (dt / DAY_SECONDS)
            self._by_order[client_order_id] = self._by_order.get(client_order_id, 0.0) + earned
            self._by_ticker[state.ticker] = self._by_ticker.get(state.ticker, 0.0) + earned
        if ts > state.last_ts:
            state.last_ts = ts
        return earned


class ToxicFlowShield:
    def __init__(
        self,
        config: ShieldConfig | None = None,
        lp_cfg: Mapping[str, Any] | None = None,
        *,
        in_book: bool = True,
    ):
        self.config = config or ShieldConfig()
        self._lp_cfg: dict[str, Any] = (
            dict(lp_cfg) if lp_cfg is not None else {"family_prefix_len": self.config.family_prefix_len}
        )
        self._in_book = in_book
        self.accrual = RealtimeAccrualTracker(in_book=in_book)
        self._quotes: dict[str, TrackedQuote] = {}
        self._quotes_by_ticker: dict[str, set[str]] = {}
        self._quotes_by_family: dict[str, set[str]] = {}
        self._pending_cancels: set[str] = set()
        self._pending_requotes: dict[str, float] = {}
        self._closing_order_ids: set[str] = set()
        self._programs: dict[str, lp.Program] = {}
        self._ticks: dict[str, float] = {}
        self._mid_history: dict[str, deque[tuple[float, float]]] = {}
        self._ticker_cooldowns: dict[str, float] = {}
        self._family_cooldowns: dict[str, float] = {}
        self._recent_pre_delta_depth: dict[tuple[str, str, float], tuple[float, float]] = {}

    def family_of(self, ticker: str) -> str:
        parts = ticker.split("-")
        if len(parts) >= 2 and parts[0] == "KXRT":
            return f"{parts[0]}-{parts[1]}"
        return lp.family(ticker, self._lp_cfg)

    def set_program(self, program: lp.Program) -> None:
        self._programs[program.ticker] = program

    def set_tick(self, ticker: str, tick: float) -> None:
        self._ticks[ticker] = tick

    def tick_for(self, ticker: str, override: float | None = None) -> float:
        if override is not None:
            return override
        return self._ticks.get(ticker, self.config.default_tick)

    def register_quote(self, quote: TrackedQuote) -> None:
        if not quote.family:
            quote.family = self.family_of(quote.ticker)
        self._quotes[quote.client_order_id] = quote
        self._quotes_by_ticker.setdefault(quote.ticker, set()).add(quote.client_order_id)
        self._quotes_by_family.setdefault(quote.family, set()).add(quote.client_order_id)
        self._pending_cancels.discard(quote.client_order_id)
        self._pending_requotes.pop(quote.client_order_id, None)
        if quote.closing:
            self._closing_order_ids.add(quote.client_order_id)

    def remove_quote(self, client_order_id: str, *, now: float | None = None) -> TrackedQuote | None:
        quote = self._quotes.pop(client_order_id, None)
        self._pending_cancels.discard(client_order_id)
        self._pending_requotes.pop(client_order_id, None)
        if quote is None:
            return None
        ts = time.time() if now is None else now
        self.accrual.close_quote(client_order_id, ts)
        ticker_ids = self._quotes_by_ticker.get(quote.ticker)
        if ticker_ids is not None:
            ticker_ids.discard(client_order_id)
            if not ticker_ids:
                self._quotes_by_ticker.pop(quote.ticker, None)
        family_ids = self._quotes_by_family.get(quote.family)
        if family_ids is not None:
            family_ids.discard(client_order_id)
            if not family_ids:
                self._quotes_by_family.pop(quote.family, None)
        return quote

    def record_part_fill(
        self, client_order_id: str, contracts: float, book: OrderbookView | None, *, now: float | None = None
    ) -> None:
        quote = self._quotes.get(client_order_id)
        if quote is None:
            return
        quote.filled += contracts
        program = self._programs.get(quote.ticker)
        if book is not None and program is not None and client_order_id not in self._pending_cancels:
            self.accrual.update(quote, book, program, self.tick_for(quote.ticker), time.time() if now is None else now)

    def active_quotes(self, ticker: str | None = None) -> list[TrackedQuote]:
        if ticker is None:
            return [q for cid, q in self._quotes.items() if cid not in self._pending_cancels]
        return [
            self._quotes[cid]
            for cid in self._quotes_by_ticker.get(ticker, ())
            if cid in self._quotes and cid not in self._pending_cancels
        ]

    def is_ticker_cooling(self, ticker: str, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        expiry = self._ticker_cooldowns.get(ticker)
        if expiry is None:
            return False
        if ts >= expiry:
            self._ticker_cooldowns.pop(ticker, None)
            return False
        return True

    def is_family_cooling(self, ticker_or_family: str, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        fam = self.family_of(ticker_or_family)
        expiry = self._family_cooldowns.get(fam)
        if expiry is None:
            return False
        if ts >= expiry:
            self._family_cooldowns.pop(fam, None)
            return False
        return True

    def can_quote(
        self,
        ticker: str,
        price: float | None = None,
        *,
        closing: bool = False,
        now: float | None = None,
    ) -> bool:
        if price is not None and not self.config.meets_price_floor(price, closing=closing):
            return False
        if closing:
            return True
        return not self.is_ticker_cooling(ticker, now=now) and not self.is_family_cooling(ticker, now=now)

    def on_snapshot(
        self,
        snapshot: OrderbookSnapshotLike,
        book: OrderbookView | None = None,
        *,
        program: lp.Program | None = None,
        tick: float | None = None,
        now: float | None = None,
    ) -> list[ShieldAction]:
        ticker = _snapshot_ticker(snapshot)
        view = book if book is not None else SnapshotBookView(snapshot.yes_levels, snapshot.no_levels)
        return self.on_book_update(ticker, view, program=program, tick=tick, now=now)

    def on_delta(
        self,
        delta: OrderbookDeltaLike,
        book: OrderbookView,
        *,
        program: lp.Program | None = None,
        tick: float | None = None,
        now: float | None = None,
    ) -> list[ShieldAction]:
        ts = time.time() if now is None else now
        ticker = delta.market_ticker
        prog = program or self._programs.get(ticker)
        eff_tick = self.tick_for(ticker, tick)

        if delta.delta < 0.0:
            post_depth = book.depth_at(delta.side, delta.price)
            pre_depth = post_depth - delta.delta
            self._recent_pre_delta_depth[(ticker, delta.side, round(delta.price, 4))] = (ts, pre_depth)

        if prog is not None:
            for quote in self.active_quotes(ticker):
                self.accrual.update(quote, book, prog, eff_tick, ts)

        actions: list[ShieldAction] = []
        if delta.delta < 0.0:
            levels = _sorted_levels(book.yes_levels() if delta.side == "yes" else book.no_levels())
            for quote in self.active_quotes(ticker):
                if quote.side != delta.side:
                    continue
                if delta.client_order_id and delta.client_order_id == quote.client_order_id:
                    continue
                if delta.price < quote.price - EPS:
                    continue
                ahead = _queue_ahead(levels, quote.price, quote.contracts, self._in_book)
                threshold = max(
                    self.config.min_queue_ahead,
                    quote.initial_queue_ahead * (1.0 - self.config.queue_drain_ratio),
                )
                if ahead < threshold - EPS:
                    actions.append(
                        self._emit_cancel(
                            quote,
                            "queue_drained",
                            ts,
                            detail={
                                "queue_ahead": ahead,
                                "threshold": threshold,
                                "initial_queue_ahead": quote.initial_queue_ahead,
                            },
                        )
                    )

        actions.extend(self._check_mid_contagion(ticker, book.mid(), ts))
        actions.extend(self._check_lip_monitor(ticker, book, prog, eff_tick, ts))
        return actions

    def on_book_update(
        self,
        ticker: str,
        book: OrderbookView,
        *,
        program: lp.Program | None = None,
        tick: float | None = None,
        now: float | None = None,
    ) -> list[ShieldAction]:
        ts = time.time() if now is None else now
        prog = program or self._programs.get(ticker)
        eff_tick = self.tick_for(ticker, tick)

        if prog is not None:
            for quote in self.active_quotes(ticker):
                self.accrual.update(quote, book, prog, eff_tick, ts)

        actions: list[ShieldAction] = []
        actions.extend(self._check_mid_contagion(ticker, book.mid(), ts))
        actions.extend(self._check_lip_monitor(ticker, book, prog, eff_tick, ts))
        return actions

    def on_trade(
        self,
        trade: TradeEventLike,
        book: OrderbookView | None = None,
        *,
        tick: float | None = None,
        pre_trade_depth: float | None = None,
        now: float | None = None,
    ) -> list[ShieldAction]:
        if trade.is_block_trade or trade.count <= 0.0:
            return []
        ts = (
            trade.event_ts_ms / 1000.0
            if now is None and trade.event_ts_ms > 0
            else (time.time() if now is None else now)
        )
        ticker = trade.market_ticker
        eff_tick = self.tick_for(ticker, tick)
        hit_side = "yes" if trade.taker_side == "no" else "no"
        trade_side_price = trade.yes_price if hit_side == "yes" else round(1.0 - trade.yes_price, 6)

        depth = self._resolve_pre_trade_depth(ticker, hit_side, trade_side_price, book, pre_trade_depth, ts)
        actions: list[ShieldAction] = []
        swept_order_ids: set[str] = set()
        sweep_triggered = False

        for quote in self.active_quotes(ticker):
            if quote.side != hit_side:
                continue
            crossed_through = trade_side_price < quote.price - EPS
            within_one_tick = trade_side_price <= quote.price + eff_tick + EPS
            if not (crossed_through or within_one_tick):
                continue
            heavy_hit = depth is not None and (
                depth <= EPS or trade.count >= self.config.sweep_depth_ratio * depth - EPS
            )
            if crossed_through or heavy_hit:
                sweep_triggered = True
                swept_order_ids.add(quote.client_order_id)
                actions.append(
                    self._emit_cancel(
                        quote,
                        "sweep_detected",
                        ts,
                        detail={
                            "trade_count": trade.count,
                            "trade_side_price": trade_side_price,
                            "pre_trade_depth": depth,
                            "crossed_through": crossed_through,
                        },
                    )
                )

        sibling_only_sweep = False
        if not sweep_triggered and not self.active_quotes(ticker) and depth is not None and depth > EPS:
            if trade.count >= self.config.sweep_depth_ratio * depth - EPS:
                sweep_triggered = True
                sibling_only_sweep = True

        if sweep_triggered:
            self._ticker_cooldowns[ticker] = max(
                self._ticker_cooldowns.get(ticker, 0.0),
                ts + self.config.sweep_cooldown_s,
            )
            actions.extend(
                self._pull_family_contagion(
                    ticker,
                    ts,
                    trigger="sweep",
                    exclude_order_ids=swept_order_ids,
                    exclude_source_ticker=sibling_only_sweep,
                )
            )
        return actions

    def on_fill(self, fill: FillEventLike, *, now: float | None = None) -> list[ShieldAction]:
        ts = time.time() if now is None else now
        quote = self._quotes.get(fill.client_order_id)
        was_closing = (quote.closing if quote is not None else False) or (
            fill.client_order_id in self._closing_order_ids
        )
        if quote is not None:
            self.accrual.flush(quote.client_order_id, ts)
            quote.contracts = max(0.0, quote.contracts - fill.count)
            if quote.contracts <= EPS:
                self.remove_quote(quote.client_order_id, now=ts)

        if fill.count <= EPS or was_closing:
            return []
        if quote is None and abs(fill.post_position) <= EPS:
            return []

        close_side = "no" if fill.purchased_side == "yes" else "yes"
        close_contracts = fill.count
        fill_price = fill.yes_price if fill.purchased_side == "yes" else round(1.0 - fill.yes_price, 6)
        return [
            CloseAction(
                ticker=fill.market_ticker,
                close_side=close_side,
                contracts=close_contracts,
                source_client_order_id=fill.client_order_id,
                source_order_id=fill.order_id,
                fill_price=fill_price,
                post_position=fill.post_position,
            )
        ]

    def _resolve_pre_trade_depth(
        self,
        ticker: str,
        side: str,
        price: float,
        book: OrderbookView | None,
        explicit_depth: float | None,
        ts: float,
    ) -> float | None:
        if explicit_depth is not None:
            return explicit_depth
        key = (ticker, side, round(price, 4))
        cached = self._recent_pre_delta_depth.get(key)
        if cached is not None and ts - cached[0] <= 1.0:
            self._recent_pre_delta_depth.pop(key, None)
            return cached[1]
        if book is not None:
            return book.depth_at(side, price)
        return None

    def _check_mid_contagion(self, ticker: str, mid: float | None, ts: float) -> list[ShieldAction]:
        if mid is None:
            return []
        history = self._mid_history.setdefault(ticker, deque())
        cutoff = ts - self.config.mid_window_s
        while history and history[0][0] < cutoff - EPS:
            history.popleft()
        history.append((ts, mid))
        if len(history) < 2:
            return []
        lo = min(m for _, m in history)
        hi = max(m for _, m in history)
        move = max(abs(mid - lo), abs(mid - hi))
        if move < self.config.contagion_mid_move - EPS:
            return []
        return self._pull_family_contagion(
            ticker,
            ts,
            trigger="mid_move",
            exclude_order_ids=set(),
            exclude_source_ticker=True,
            detail={"source_ticker": ticker, "mid_move": round(move, 6)},
        )

    def _pull_family_contagion(
        self,
        source_ticker: str,
        ts: float,
        *,
        trigger: str,
        exclude_order_ids: set[str],
        exclude_source_ticker: bool,
        detail: dict[str, Any] | None = None,
    ) -> list[ShieldAction]:
        fam = self.family_of(source_ticker)
        self._family_cooldowns[fam] = max(
            self._family_cooldowns.get(fam, 0.0),
            ts + self.config.contagion_cooldown_s,
        )
        actions: list[ShieldAction] = []
        for cid in list(self._quotes_by_family.get(fam, ())):
            if cid in self._pending_cancels or cid in exclude_order_ids:
                continue
            quote = self._quotes.get(cid)
            if quote is None or quote.closing:
                continue
            if exclude_source_ticker and quote.ticker == source_ticker:
                continue
            meta = {"family": fam, "source_ticker": source_ticker, "trigger": trigger}
            if detail:
                meta.update(detail)
            actions.append(self._emit_cancel(quote, "family_contagion", ts, detail=meta))
        return actions

    def _check_lip_monitor(
        self,
        ticker: str,
        book: OrderbookView,
        program: lp.Program | None,
        tick: float,
        ts: float,
    ) -> list[ShieldAction]:
        active = self.active_quotes(ticker)
        if not active:
            return []
        yes = _sorted_levels(book.yes_levels())
        no = _sorted_levels(book.no_levels())
        best_yes = _level_price(book.best_yes_bid())
        if best_yes is None and yes:
            best_yes = yes[0][0]
        best_no = _level_price(book.best_no_bid())
        if best_no is None and no:
            best_no = no[0][0]

        actions: list[ShieldAction] = []
        for quote in active:
            other_best = best_no if quote.side == "yes" else best_yes
            if other_best is not None and other_best + quote.price >= 1.0 - EPS:
                actions.append(
                    self._emit_cancel(
                        quote,
                        "would_cross",
                        ts,
                        detail={"other_best": other_best, "price": quote.price},
                    )
                )
                continue
            if not self.config.meets_price_floor(quote.price, closing=quote.closing):
                actions.append(
                    self._emit_cancel(
                        quote,
                        "below_price_min",
                        ts,
                        detail={"price": quote.price, "price_min": self.config.price_min},
                    )
                )
                continue
            if program is None:
                continue

            mine = yes if quote.side == "yes" else no
            scored_mine = mine if self._in_book else lp.with_order(mine, quote.price, quote.contracts)
            side_score = lp.score_side(scored_mine, program.target, program.discount, tick)
            if not side_score.qualifies or side_score.ref is None:
                actions.append(
                    self._emit_cancel(
                        quote,
                        "side_below_target",
                        ts,
                        detail={"depth": side_score.depth, "target": program.target},
                    )
                )
                continue

            share = lp.my_share(
                mine,
                program.target,
                program.discount,
                tick,
                quote.price,
                quote.contracts,
                self._in_book,
            )
            ref = side_score.ref
            ref_drifted = abs(ref - quote.price) >= self.config.ref_requote_ticks * tick - EPS
            if share <= 0.0 or ref_drifted:
                if other_best is not None and other_best + ref >= 1.0 - EPS:
                    actions.append(
                        self._emit_cancel(
                            quote,
                            "would_cross",
                            ts,
                            detail={"other_best": other_best, "target_ref": ref},
                        )
                    )
                    continue
                if not self.config.meets_price_floor(ref, closing=quote.closing):
                    actions.append(
                        self._emit_cancel(
                            quote,
                            "below_price_min",
                            ts,
                            detail={"target_ref": ref, "price_min": self.config.price_min},
                        )
                    )
                    continue
                prev_target = self._pending_requotes.get(quote.client_order_id)
                if prev_target is not None and abs(prev_target - ref) < EPS:
                    continue
                self._pending_requotes[quote.client_order_id] = ref
                reason = "share_zero" if share <= 0.0 else "ref_moved"
                actions.append(
                    RequoteAction(
                        client_order_id=quote.client_order_id,
                        exchange_order_id=quote.exchange_order_id,
                        ticker=quote.ticker,
                        side=quote.side,
                        old_price=quote.price,
                        new_price=ref,
                        contracts=quote.contracts,
                        reason=reason,
                        closing=quote.closing,
                        share=share,
                        detail={"ref": ref, "share": share, "best": side_score.best},
                    )
                )
        return actions

    def _emit_cancel(
        self,
        quote: TrackedQuote,
        reason: str,
        ts: float,
        *,
        detail: dict[str, Any] | None = None,
    ) -> CancelAction:
        self._pending_cancels.add(quote.client_order_id)
        self._pending_requotes.pop(quote.client_order_id, None)
        self.accrual.close_quote(quote.client_order_id, ts)
        return CancelAction(
            client_order_id=quote.client_order_id,
            exchange_order_id=quote.exchange_order_id,
            ticker=quote.ticker,
            side=quote.side,
            reason=reason,
            price=quote.price,
            contracts=quote.contracts,
            detail=detail or {},
        )
