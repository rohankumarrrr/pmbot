from __future__ import annotations

import math
import os
import sqlite3
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from .readonly_db import ReadOnlySQLite

RECENT_RFQS = 40
RECENT_RFQS_BUFFER = 4000
RECENT_WEATHER = 45
TOP_REJECT_REASONS = 10
BELOW_ANY_ROWID = -(1 << 63)
CITY_MAXIMA = ("last_ts", "observed_max_f", "forecast_rem_max_f", "max_abs_edge")


class InsertOnlyTableTotals:
    table: str
    identity_column: str

    def __init__(self) -> None:
        self.first_counted: sqlite3.Row | None = None
        self.last_counted: sqlite3.Row | None = None

    def counted_rows_are_still_there(self, db: ReadOnlySQLite) -> bool:
        if self.last_counted is None:
            return True
        return (
            self._row(db, "ORDER BY rowid ASC LIMIT 1") == self.first_counted
            and self._row(db, "WHERE rowid = ?", self.last_counted[0]) == self.last_counted
        )

    def count_new_rows(self, db: ReadOnlySQLite) -> None:
        self.add_rows_above(db, BELOW_ANY_ROWID if self.last_counted is None else self.last_counted[0])
        self.first_counted = self._row(db, "ORDER BY rowid ASC LIMIT 1")
        self.last_counted = self._row(db, "ORDER BY rowid DESC LIMIT 1")

    def _row(self, db: ReadOnlySQLite, which: str, *params: Any) -> sqlite3.Row | None:
        return db.one(f"SELECT rowid, ts, {self.identity_column} FROM {self.table} {which}", params)

    def add_rows_above(self, db: ReadOnlySQLite, rowid: int) -> None:
        raise NotImplementedError

    def result(self, db: ReadOnlySQLite) -> tuple:
        raise NotImplementedError


class SqliteCompensatedSum:
    __slots__ = ("total", "error")

    def __init__(self) -> None:
        self.total = 0.0
        self.error = 0.0

    def add(self, value: float) -> None:
        old = self.total
        new = old + value
        self.error += (old - new) + value if abs(old) > abs(value) else (value - new) + old
        self.total = new

    def value(self) -> float:
        return self.total + self.error


def _tuples(db: ReadOnlySQLite, sql: str, params: list[Any]) -> sqlite3.Cursor:
    cur = db.conn.cursor()
    cur.row_factory = None
    return cur.execute(sql, params)


def _max_ignoring_none(a: float | None, b: float | None) -> float | None:
    return b if a is None else a if b is None else max(a, b)


def _descending_with_sqlite_group_by_ties(
    rows: Iterable[dict[str, Any]], value: Callable[[dict[str, Any]], float], group: Callable[[dict[str, Any]], str]
) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (value(r), group(r)), reverse=True)


class AccrualTotals(InsertOnlyTableTotals):
    table = "sbe_lp_accruals"
    identity_column = "ticker"

    def __init__(self) -> None:
        super().__init__()
        self.usd_by_bucket: defaultdict[int, SqliteCompensatedSum] = defaultdict(SqliteCompensatedSum)
        self.usd_by_ticker: defaultdict[str, SqliteCompensatedSum] = defaultdict(SqliteCompensatedSum)
        self.last_ts_by_ticker: defaultdict[str, float] = defaultdict(lambda: -math.inf)

    def add_rows_above(self, db: ReadOnlySQLite, rowid: int) -> None:
        usd_by_bucket, usd_by_ticker, last_ts_by_ticker = self.usd_by_bucket, self.usd_by_ticker, self.last_ts_by_ticker
        for bucket, ts, ticker, delta_usd in _tuples(
            db,
            """SELECT CAST(ts / 300 AS INTEGER) * 300, ts, ticker, delta_usd
               FROM sbe_lp_accruals WHERE rowid > ? ORDER BY rowid""",
            [rowid],
        ):
            usd_by_bucket[bucket].add(delta_usd)
            usd_by_ticker[ticker].add(delta_usd)
            if ts > last_ts_by_ticker[ticker]:
                last_ts_by_ticker[ticker] = ts

    def result(self, db: ReadOnlySQLite) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        buckets = [{"bucket": bucket, "d": usd.value()} for bucket, usd in sorted(self.usd_by_bucket.items())]
        markets = [
            {"ticker": ticker, "accrued_usd": usd.value(), "last_ts": self.last_ts_by_ticker[ticker]}
            for ticker, usd in self.usd_by_ticker.items()
        ]
        return buckets, _descending_with_sqlite_group_by_ties(markets, lambda r: r["accrued_usd"], lambda r: r["ticker"])


class RfqTotals(InsertOnlyTableTotals):
    table = "sbe_rfq_signals"
    identity_column = "rfq_id"

    def __init__(self) -> None:
        super().__init__()
        self.count_by_legs_quoted_spread_reasons: defaultdict[tuple[int, int, float | None, str | None], int] = defaultdict(int)
        self.newest_ts_and_negative_rowid: list[tuple[float, int]] = []

    def add_rows_above(self, db: ReadOnlySQLite, rowid: int) -> None:
        counts, newest = self.count_by_legs_quoted_spread_reasons, self.newest_ts_and_negative_rowid
        for row, ts, leg_count, should_quote, spread, reasons in _tuples(
            db,
            """SELECT rowid, ts, leg_count, should_quote,
                      CASE WHEN should_quote = 1 AND yes_bid > 0 AND no_bid > 0 THEN ROUND(1.0 - yes_bid - no_bid, 2) END,
                      CASE WHEN should_quote = 0 THEN reject_reasons END
               FROM sbe_rfq_signals WHERE rowid > ? ORDER BY rowid""",
            [rowid],
        ):
            counts[leg_count, should_quote, spread, reasons] += 1
            newest.append((ts, -row))
            if len(newest) >= RECENT_RFQS_BUFFER:
                newest.sort()
                del newest[:-RECENT_RFQS]
        newest.sort()
        del newest[:-RECENT_RFQS]

    def result(self, db: ReadOnlySQLite) -> tuple:
        by_legs: dict[int, dict[str, int]] = {}
        spreads: dict[float, int] = defaultdict(int)
        rejects: dict[str, int] = defaultdict(int)
        for (leg_count, should_quote, spread, reasons), n in self.count_by_legs_quoted_spread_reasons.items():
            leg = by_legs.setdefault(leg_count, {"leg_count": leg_count, "evaluated": 0, "quoted": 0})
            leg["evaluated"] += n
            leg["quoted"] += should_quote * n
            if spread is not None:
                spreads[spread] += n
            if reasons is not None:
                rejects[reasons] += n
        evaluated = sum(r["evaluated"] for r in by_legs.values())
        summary = {
            "evaluated": evaluated,
            "quoted": sum(r["quoted"] for r in by_legs.values()),
            "avg_legs": sum(legs * r["evaluated"] for legs, r in by_legs.items()) / evaluated if evaluated else None,
        }
        reject_rows = _descending_with_sqlite_group_by_ties(
            ({"reject_reasons": reasons, "n": n} for reasons, n in rejects.items()),
            lambda r: r["n"],
            lambda r: r["reject_reasons"],
        )
        newest_rowids = [-negative_rowid for _, negative_rowid in self.newest_ts_and_negative_rowid]
        recent = db.query(
            f"""SELECT rfq_id, ts, market_ticker, collection_ticker, leg_count, allowed_leg_misses,
                       contracts, target_cost, p_low, p_mid, p_high, yes_bid, no_bid, should_quote, reject_reasons
                FROM sbe_rfq_signals
                WHERE rowid IN ({",".join("?" * len(newest_rowids))})
                ORDER BY ts DESC, rowid ASC""",
            newest_rowids,
        )
        return (
            summary,
            [by_legs[legs] for legs in sorted(by_legs)],
            [{"spread": spread, "n": spreads[spread]} for spread in sorted(spreads)],
            reject_rows[:TOP_REJECT_REASONS],
            recent,
        )


class WeatherTotals(InsertOnlyTableTotals):
    table = "sbe_weather_signals"
    identity_column = "ticker"

    def __init__(self) -> None:
        super().__init__()
        self.newest_by_ticker: dict[str, sqlite3.Row] = {}
        self._start_target_date(None)

    def _start_target_date(self, target_date: str | None) -> None:
        self.latest_target_date = target_date
        self.newest_by_ticker_on_latest_date: dict[str, sqlite3.Row] = {}
        self.city_maxima_on_latest_date: dict[str, dict[str, float | None]] = {}
        self.icao_state_tickers_on_latest_date: set[tuple[str, str, str]] = set()

    def add_rows_above(self, db: ReadOnlySQLite, rowid: int) -> None:
        for r in db.query(
            """SELECT id, ts, ticker, icao, target_date, observed_max_f, forecast_rem_max_f, hard_state, fair_prob,
                      market_bid, market_ask, edge, recommended_side, recommended_price, is_favorite_maker
               FROM sbe_weather_signals
               WHERE id IN (SELECT MAX(id) FROM sbe_weather_signals WHERE id > ? GROUP BY ticker, target_date)
               ORDER BY id""",
            [rowid],
        ):
            self.newest_by_ticker[r["ticker"]] = r
            if self.latest_target_date is None or r["target_date"] > self.latest_target_date:
                self._start_target_date(r["target_date"])
            if r["target_date"] == self.latest_target_date:
                self.newest_by_ticker_on_latest_date[r["ticker"]] = r
        for r in db.query(
            """SELECT icao, hard_state, ticker, MAX(ts) AS last_ts, MAX(observed_max_f) AS observed_max_f,
                      MAX(forecast_rem_max_f) AS forecast_rem_max_f, MAX(ABS(edge)) AS max_abs_edge
               FROM sbe_weather_signals WHERE id > ? AND target_date = ?
               GROUP BY icao, hard_state, ticker""",
            [rowid, self.latest_target_date],
        ):
            city = self.city_maxima_on_latest_date.setdefault(r["icao"], dict.fromkeys(CITY_MAXIMA))
            for name in CITY_MAXIMA:
                city[name] = _max_ignoring_none(city[name], r[name])
            self.icao_state_tickers_on_latest_date.add((r["icao"], r["hard_state"], r["ticker"]))

    def result(self, db: ReadOnlySQLite) -> tuple:
        tickers = Counter((icao, state) for icao, state, _ in self.icao_state_tickers_on_latest_date)
        cities = [
            {
                "icao": icao,
                "target_date": self.latest_target_date,
                **maxima,
                "dead_tickers": tickers[icao, "dead"],
                "locked_tickers": tickers[icao, "locked"],
                "open_tickers": tickers[icao, "open"],
            }
            for icao, maxima in sorted(self.city_maxima_on_latest_date.items())
        ]
        largest_edges = sorted(self.newest_by_ticker_on_latest_date.values(), key=lambda r: (-abs(r["edge"]), r["id"]))
        newest = sorted(self.newest_by_ticker.values(), key=lambda r: r["id"])
        return self.latest_target_date, cities, largest_edges[:RECENT_WEATHER], newest


class ShadowTotals:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._file_id: tuple[int, int] | None = None
        self._fully_counted: dict[type[InsertOnlyTableTotals], InsertOnlyTableTotals] = {}

    def read(self, db: ReadOnlySQLite, kind: type[InsertOnlyTableTotals]) -> tuple:
        with self._lock:
            self._forget_totals_of_another_file(db)
            db.conn.execute("BEGIN")
            try:
                totals = self._fully_counted.pop(kind, None)
                if totals is None or not totals.counted_rows_are_still_there(db):
                    totals = kind()
                totals.count_new_rows(db)
                self._fully_counted[kind] = totals
                return totals.result(db)
            finally:
                db.conn.rollback()

    def _forget_totals_of_another_file(self, db: ReadOnlySQLite) -> None:
        stat = os.stat(db.path)
        file_id = (stat.st_dev, stat.st_ino)
        if file_id != self._file_id:
            self._file_id = file_id
            self._fully_counted.clear()
