"""Integer-scaled L2 order book and sequence-gap tracking for Kalshi SBE streams."""

from __future__ import annotations

from dataclasses import dataclass, field

from .kalshi.sbe import OrderbookDelta, OrderbookSnapshot

CENTICENTS_PER_DOLLAR = 10_000
CENTICONTRACTS_PER_CONTRACT = 100


def _to_centicents(price: float) -> int:
    return round(price * CENTICENTS_PER_DOLLAR)


def _to_centicontracts(qty: float) -> int:
    return round(qty * CENTICONTRACTS_PER_CONTRACT)


@dataclass(slots=True)
class OrderBook:
    ticker: str
    yes: dict[int, int] = field(default_factory=dict)
    no: dict[int, int] = field(default_factory=dict)
    clock: int = 0

    def _side_map(self, side: str) -> dict[int, int]:
        if side == "yes":
            return self.yes
        if side == "no":
            return self.no
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")

    def apply_snapshot(self, msg: OrderbookSnapshot) -> None:
        self.ticker = msg.market_ticker
        self.yes.clear()
        self.no.clear()
        for price, qty in msg.yes_levels:
            qty_cc = _to_centicontracts(qty)
            if qty_cc > 0:
                self.yes[_to_centicents(price)] = qty_cc
        for price, qty in msg.no_levels:
            qty_cc = _to_centicontracts(qty)
            if qty_cc > 0:
                self.no[_to_centicents(price)] = qty_cc
        self.clock = msg.clock

    def apply_delta(self, msg: OrderbookDelta) -> None:
        if msg.clock > 0 and self.clock > 0 and msg.clock < self.clock:
            return
        levels = self._side_map(msg.side)
        price_cc = _to_centicents(msg.price)
        new_qty = levels.get(price_cc, 0) + _to_centicontracts(msg.delta)
        if new_qty <= 0:
            levels.pop(price_cc, None)
        else:
            levels[price_cc] = new_qty
        if msg.clock > self.clock:
            self.clock = msg.clock

    def yes_levels(self) -> list[tuple[float, float]]:
        return [
            (price_cc / CENTICENTS_PER_DOLLAR, qty_cc / CENTICONTRACTS_PER_CONTRACT)
            for price_cc, qty_cc in sorted(self.yes.items(), reverse=True)
        ]

    def no_levels(self) -> list[tuple[float, float]]:
        return [
            (price_cc / CENTICENTS_PER_DOLLAR, qty_cc / CENTICONTRACTS_PER_CONTRACT)
            for price_cc, qty_cc in sorted(self.no.items(), reverse=True)
        ]

    def levels(self) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
        return self.yes_levels(), self.no_levels()

    def best_yes_bid(self) -> float | None:
        if not self.yes:
            return None
        return max(self.yes) / CENTICENTS_PER_DOLLAR

    def best_no_bid(self) -> float | None:
        if not self.no:
            return None
        return max(self.no) / CENTICENTS_PER_DOLLAR

    def best_yes_ask(self) -> float | None:
        if not self.no:
            return None
        return (CENTICENTS_PER_DOLLAR - max(self.no)) / CENTICENTS_PER_DOLLAR

    def best_no_ask(self) -> float | None:
        if not self.yes:
            return None
        return (CENTICENTS_PER_DOLLAR - max(self.yes)) / CENTICENTS_PER_DOLLAR

    def mid(self) -> float | None:
        if not self.yes or not self.no:
            return None
        yes_bid_cc = max(self.yes)
        yes_ask_cc = CENTICENTS_PER_DOLLAR - max(self.no)
        return (yes_bid_cc + yes_ask_cc) / (2 * CENTICENTS_PER_DOLLAR)

    def spread(self) -> float | None:
        if not self.yes or not self.no:
            return None
        yes_bid_cc = max(self.yes)
        yes_ask_cc = CENTICENTS_PER_DOLLAR - max(self.no)
        return (yes_ask_cc - yes_bid_cc) / CENTICENTS_PER_DOLLAR

    def depth_at(self, side: str, price: float) -> float:
        levels = self._side_map(side)
        return levels.get(_to_centicents(price), 0) / CENTICONTRACTS_PER_CONTRACT

    def queue_ahead(self, side: str, price: float) -> float:
        levels = self._side_map(side)
        price_cc = _to_centicents(price)
        total_cc = sum(qty_cc for p_cc, qty_cc in levels.items() if p_cc >= price_cc)
        return total_cc / CENTICONTRACTS_PER_CONTRACT


class BookManager:
    def __init__(self) -> None:
        self.books: dict[str, OrderBook] = {}
        self._expected_seq: dict[int, int] = {}
        self._sid_tickers: dict[int, set[str]] = {}

    def get(self, ticker: str) -> OrderBook | None:
        return self.books.get(ticker)

    def book(self, ticker: str) -> OrderBook:
        ob = self.books.get(ticker)
        if ob is None:
            ob = OrderBook(ticker=ticker)
            self.books[ticker] = ob
        return ob

    def levels(self, ticker: str) -> tuple[list[tuple[float, float]], list[tuple[float, float]]] | None:
        ob = self.books.get(ticker)
        return ob.levels() if ob is not None else None

    def expected_seq(self, sid: int) -> int | None:
        return self._expected_seq.get(sid)

    def sid_tickers(self, sid: int) -> set[str]:
        return set(self._sid_tickers.get(sid, ()))

    def reset_sid(self, sid: int) -> set[str]:
        self._expected_seq.pop(sid, None)
        return self._sid_tickers.pop(sid, set())

    def clear_sid(self, sid: int) -> set[str]:
        tickers = self.reset_sid(sid)
        still_tracked = {t for s in self._sid_tickers.values() for t in s}
        for ticker in tickers - still_tracked:
            self.books.pop(ticker, None)
        return tickers

    def check_seq(self, sid: int, seq: int | None) -> bool:
        if seq is None:
            return False
        expected = self._expected_seq.get(sid)
        if expected is None:
            self._expected_seq[sid] = seq + 1
            return False
        if seq == expected:
            self._expected_seq[sid] = seq + 1
            return False
        if seq > expected:
            self._expected_seq[sid] = seq + 1
        return True

    def apply(self, msg: OrderbookSnapshot | OrderbookDelta) -> bool:
        expected = self._expected_seq.get(msg.sid)
        gap_detected = self.check_seq(msg.sid, msg.seq)
        stale_seq = msg.seq is not None and expected is not None and msg.seq < expected
        self._sid_tickers.setdefault(msg.sid, set()).add(msg.market_ticker)
        ob = self.book(msg.market_ticker)
        if isinstance(msg, OrderbookSnapshot):
            if not stale_seq or msg.clock >= ob.clock:
                ob.apply_snapshot(msg)
        else:
            if not stale_seq:
                ob.apply_delta(msg)
        return gap_detected

    def apply_snapshot(self, msg: OrderbookSnapshot) -> bool:
        return self.apply(msg)

    def apply_delta(self, msg: OrderbookDelta) -> bool:
        return self.apply(msg)
