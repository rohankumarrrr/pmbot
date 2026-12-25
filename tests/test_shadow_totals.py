from __future__ import annotations

import os
import random
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from pmbot.sbe_shadow import SCHEMA_SQL
from pmbot.web import collectors
from pmbot.web.collectors import MarketMetaCache, collect_sbe_engines
from pmbot.web.readonly_db import ReadOnlySQLite, open_readonly
from pmbot.web.server import DashboardStore
from pmbot.web.shadow_totals import AccrualTotals, RfqTotals, ShadowTotals, WeatherTotals

T0 = 1_800_000_000.0
REASONS = ['["a"]', '["a", "b"]', '["b"]', *(f'["r{i}"]' for i in range(11))]
DATES = [f"2027-01-{d:02d}" for d in range(10, 20)]

LATEST_DATE = "(SELECT MAX(target_date) FROM sbe_weather_signals)"
WHOLE_TABLE_STATEMENTS = {
    AccrualTotals: [
        "SELECT CAST(ts / 300 AS INTEGER) * 300 AS bucket, SUM(delta_usd) AS d FROM sbe_lp_accruals GROUP BY bucket ORDER BY bucket ASC",
        "SELECT ticker, SUM(delta_usd) AS accrued_usd, MAX(ts) AS last_ts FROM sbe_lp_accruals GROUP BY ticker ORDER BY accrued_usd DESC",
    ],
    RfqTotals: [
        "SELECT COUNT(*) AS evaluated, SUM(should_quote) AS quoted, AVG(leg_count) AS avg_legs FROM sbe_rfq_signals",
        """SELECT leg_count, COUNT(*) AS evaluated, SUM(should_quote) AS quoted FROM sbe_rfq_signals
           GROUP BY leg_count ORDER BY leg_count ASC""",
        """SELECT ROUND(1.0 - yes_bid - no_bid, 2) AS spread, COUNT(*) AS n FROM sbe_rfq_signals
           WHERE should_quote = 1 AND yes_bid > 0 AND no_bid > 0 GROUP BY spread ORDER BY spread ASC""",
        """SELECT reject_reasons, COUNT(*) AS n FROM sbe_rfq_signals WHERE should_quote = 0
           GROUP BY reject_reasons ORDER BY n DESC LIMIT 10""",
        """SELECT rfq_id, ts, market_ticker, collection_ticker, leg_count, allowed_leg_misses,
                  contracts, target_cost, p_low, p_mid, p_high, yes_bid, no_bid, should_quote, reject_reasons
           FROM sbe_rfq_signals ORDER BY ts DESC LIMIT 40""",
    ],
    WeatherTotals: [
        "SELECT MAX(target_date) AS d FROM sbe_weather_signals",
        f"""SELECT icao, target_date, MAX(ts) AS last_ts, MAX(observed_max_f) AS observed_max_f,
                   MAX(forecast_rem_max_f) AS forecast_rem_max_f,
                   COUNT(DISTINCT CASE WHEN hard_state = 'dead' THEN ticker END) AS dead_tickers,
                   COUNT(DISTINCT CASE WHEN hard_state = 'locked' THEN ticker END) AS locked_tickers,
                   COUNT(DISTINCT CASE WHEN hard_state = 'open' THEN ticker END) AS open_tickers,
                   MAX(ABS(edge)) AS max_abs_edge
            FROM sbe_weather_signals WHERE target_date = {LATEST_DATE} GROUP BY icao, target_date ORDER BY icao ASC""",
        f"""SELECT id, ts, ticker, icao, target_date, observed_max_f, forecast_rem_max_f, hard_state, fair_prob, market_bid,
                   market_ask, edge, recommended_side, recommended_price, is_favorite_maker
            FROM sbe_weather_signals
            WHERE id IN (SELECT MAX(id) FROM sbe_weather_signals WHERE target_date = {LATEST_DATE} GROUP BY ticker)
            ORDER BY ABS(edge) DESC LIMIT 45""",
        """SELECT id, ts, ticker, icao, target_date, observed_max_f, forecast_rem_max_f, hard_state, fair_prob, market_bid,
                  market_ask, edge, recommended_side, recommended_price, is_favorite_maker
           FROM sbe_weather_signals WHERE id IN (SELECT MAX(id) FROM sbe_weather_signals GROUP BY ticker)""",
    ],
}
KINDS = list(WHOLE_TABLE_STATEMENTS)
TABLES = [kind.table for kind in KINDS]


SQLITE_SUM_IS_COMPENSATED = sqlite3.sqlite_version_info >= (3, 43)


def _exact_repr(value):
    if isinstance(value, float) and not SQLITE_SUM_IS_COMPENSATED:
        value = round(value, 9)
    return repr(value)


def _rows(result) -> list[dict]:
    result = result if isinstance(result, list) else [result]
    return [{k: _exact_repr(v) for k, v in dict(r).items()} for r in result]


def _from_whole_table(db: ReadOnlySQLite, kind) -> list[list[dict]]:
    return [_rows(db.query(sql)) for sql in WHOLE_TABLE_STATEMENTS[kind]]


def _from_totals(db: ReadOnlySQLite, kind, totals: ShadowTotals) -> list[list[dict]]:
    first, *rest = totals.read(db, kind)
    if kind is WeatherTotals:
        first = {"d": first}
    if kind is RfqTotals and not first["evaluated"]:
        first = {**first, "quoted": None}
    return [_rows(first), *map(_rows, rest)]


def _assert_equal(path: Path, totals: ShadowTotals) -> None:
    with open_readonly(path) as db:
        for kind in KINDS:
            assert _from_totals(db, kind, totals) == _from_whole_table(db, kind), kind.__name__


BIDS_WITH_ZERO_SPREAD = (0.5, 0.5)
BIDS_WITH_NEGATIVE_ZERO_SPREAD = (0.9, 0.1)
EQUAL_TS, CLOCK_STEPS_BACK = 0.0, -3.0
TODAY, YESTERDAY = 0, 1
INTERRUPT = 1


class BotWritingManyTies:
    def __init__(self, path: Path, seed: int = 0) -> None:
        self.con = sqlite3.connect(path)
        self.con.executescript(SCHEMA_SQL)
        self.rng = random.Random(seed)
        self.ts = T0
        self.day = 0
        self.n = seed * 1_000_000

    def add(self, accruals: int = 0, rfqs: int = 0, weather: int = 0) -> None:
        rng = self.rng
        for _ in range(accruals):
            delta = rng.choice([0.1, 0.00005, 0.0, rng.random(), rng.random() * 1e-9, 1e6 * rng.random()])
            self.con.execute(
                "INSERT INTO sbe_lp_accruals (ts, ticker, accrued_usd, delta_usd, active_quotes) VALUES (?,?,?,?,?)",
                (self._now(), f"MKT-{rng.randrange(25)}", 0.0, delta, rng.randrange(4)),
            )
        for _ in range(rfqs):
            self.n += 1
            quote = rng.random() < 0.5
            yes, no = rng.choice(
                [BIDS_WITH_ZERO_SPREAD, BIDS_WITH_NEGATIVE_ZERO_SPREAD, (0.4, 0.35), (0.0, 0.3), (0.31, rng.random() / 2)]
            )
            reasons = "[]" if quote else rng.choice(REASONS)
            self.con.execute(
                "INSERT OR IGNORE INTO sbe_rfq_signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (f"rfq-{self.n}", self._now(), "COMBO", "COLL", rng.randint(2, 6), 0, 10, None)
                + (0.1, 0.2, 0.3, yes, no, int(quote), reasons, "[]"),
            )
        if rfqs:
            self.con.execute("UPDATE sbe_rfq_signals SET deleted_ts = ? WHERE rowid % 3 = 0 AND deleted_ts IS NULL", (self.ts,))
        for _ in range(weather):
            city = rng.randrange(5)
            day = max(0, self.day - rng.choice([TODAY, TODAY, TODAY, YESTERDAY]))
            ticker_on_several_dates = f"WX-{city}-{rng.randrange(20)}"
            ticker = ticker_on_several_dates if rng.random() < 0.3 else f"{ticker_on_several_dates}-{day}"
            observed, forecast = rng.choice([None, 60.0, 71.5]), rng.choice([None, 65.0])
            edge = rng.choice([0.1, -0.1, 0.0, rng.random() - 0.5])
            self.con.execute(
                """INSERT INTO sbe_weather_signals (ts, ticker, event_ticker, icao, target_date, observed_max_f, forecast_rem_max_f,
                       hard_state, fair_prob, market_bid, market_ask, edge, recommended_side, recommended_price, is_favorite_maker)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self._now(), ticker, "EV", f"K{city}", DATES[day], observed, forecast, rng.choice(["dead", "locked", "open"]))
                + (0.5, 0.4, 0.6, edge, rng.choice([None, "yes", "no"]), rng.choice([None, 0.4]), rng.randrange(2)),
            )
        self.con.commit()

    def _now(self) -> float:
        self.ts += self.rng.choice([EQUAL_TS, EQUAL_TS, 0.5, 40.0, CLOCK_STEPS_BACK])
        return self.ts


@pytest.mark.parametrize("seed", range(8))
def test_totals_equal_whole_table_statements_while_rows_arrive_across_midnights(tmp_path, seed):
    path = tmp_path / "shadow.sqlite"
    bot = BotWritingManyTies(path, seed)
    totals = ShadowTotals()
    _assert_equal(path, totals)
    for step in range(20):
        bot.add(*(bot.rng.choice([0, 1, 5, 60]) for _ in range(3)))
        midnight = step % 6 == 5
        bot.day += midnight
        _assert_equal(path, totals)


def _swap_for_other_rows(path: Path, bot: BotWritingManyTies) -> None:
    other = path.with_name("other.sqlite")
    BotWritingManyTies(other, seed=99).add(80, 80, 80)
    os.replace(other, path)


def _swap_for_copy_without_a_middle_row(path: Path, bot: BotWritingManyTies) -> None:
    other = path.with_name("other.sqlite")
    bot.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    shutil.copy(path, other)
    con = sqlite3.connect(other)
    for table in TABLES:
        con.execute(f"DELETE FROM {table} WHERE rowid = 20")
    con.commit()
    con.close()
    bot.con.close()
    os.replace(other, path)


def _lose_newest_rows_and_reuse_their_rowids(path: Path, bot: BotWritingManyTies) -> None:
    for table in TABLES:
        bot.con.execute(f"DELETE FROM {table} WHERE rowid > 30")
    bot.con.execute("DELETE FROM sqlite_sequence")
    bot.add(70, 70, 70)


def _lose_newest_rows(path: Path, bot: BotWritingManyTies) -> None:
    for table in TABLES:
        bot.con.execute(f"DELETE FROM {table} WHERE rowid > 30")
    bot.con.commit()


def _prune_oldest_rows(path: Path, bot: BotWritingManyTies) -> None:
    for table in TABLES:
        bot.con.execute(f"DELETE FROM {table} WHERE rowid < 30")
    bot.con.commit()


def _empty_tables(path: Path, bot: BotWritingManyTies) -> None:
    for table in TABLES:
        bot.con.execute(f"DELETE FROM {table}")
    bot.con.commit()


@pytest.mark.parametrize(
    "change",
    [
        _swap_for_other_rows,
        _swap_for_copy_without_a_middle_row,
        _lose_newest_rows_and_reuse_their_rowids,
        _lose_newest_rows,
        _prune_oldest_rows,
        _empty_tables,
    ],
)
def test_totals_start_again_when_counted_rows_are_gone(tmp_path, change):
    path = tmp_path / "shadow.sqlite"
    bot = BotWritingManyTies(path)
    bot.add(60, 60, 60)
    totals = ShadowTotals()
    _assert_equal(path, totals)
    change(path, bot)
    _assert_equal(path, totals)


def test_missing_table_raises_as_before_and_totals_recover(tmp_path):
    path = tmp_path / "shadow.sqlite"
    bot = BotWritingManyTies(path)
    bot.add(30, 30, 30)
    totals = ShadowTotals()
    _assert_equal(path, totals)
    for kind in KINDS:
        bot.con.execute(f"ALTER TABLE {kind.table} RENAME TO gone")
        with open_readonly(path) as db, pytest.raises(sqlite3.OperationalError, match="no such table"):
            totals.read(db, kind)
        bot.con.execute(f"ALTER TABLE gone RENAME TO {kind.table}")
    bot.add(5, 5, 5)
    _assert_equal(path, totals)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("instructions", [100, 500, 1000, 2000])
def test_a_scan_that_fails_half_way_counts_no_row_twice(tmp_path, kind, instructions):
    path = tmp_path / "shadow.sqlite"
    bot = BotWritingManyTies(path)
    bot.add(40, 40, 40)
    totals = ShadowTotals()
    _assert_equal(path, totals)
    bot.add(200, 200, 200)
    with open_readonly(path) as db:
        db.conn.set_progress_handler(lambda: INTERRUPT, instructions)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            totals.read(db, kind)
        db.conn.set_progress_handler(None, 0)
        assert _from_totals(db, kind, totals) == _from_whole_table(db, kind)
    _assert_equal(path, totals)


def test_totals_of_two_databases_and_two_dashboards_stay_apart(tmp_path):
    paths = [tmp_path / "a.sqlite", tmp_path / "b.sqlite"]
    bots = [BotWritingManyTies(p, seed) for seed, p in enumerate(paths)]
    totals = [DashboardStore(tmp_path, sbe_db=p, allow_ssh=False).shadow_totals for p in paths]
    handed_both_files_in_turns = ShadowTotals()
    rfq_totals_by_round = []
    for _ in range(3):
        for path, bot, own in zip(paths, bots, totals):
            bot.add(20, 20, 20)
            _assert_equal(path, own)
            _assert_equal(path, handed_both_files_in_turns)
        rfq_totals_by_round.append([own._fully_counted[RfqTotals] for own in totals])
    first_round, *later_rounds = rfq_totals_by_round
    neither_started_again = all(r == first_round for r in later_rounds)
    assert neither_started_again
    assert first_round[0] is not first_round[1]


def test_sqlite_instructions_per_refresh_follow_new_rows_not_table_size(tmp_path, monkeypatch):
    (tmp_path / "data" / "tape").mkdir(parents=True)
    path = tmp_path / "data" / "sbe_shadow.sqlite"
    instructions = 0

    @contextmanager
    def open_readonly_counting_instructions(db_path, **kwargs):
        def count_ten() -> None:
            nonlocal instructions
            instructions += 10

        with open_readonly(db_path, **kwargs) as db:
            if Path(db_path) == path:
                db.conn.set_progress_handler(count_ten, 10)
            yield db

    monkeypatch.setattr(collectors, "open_readonly", open_readonly_counting_instructions)
    store = DashboardStore(tmp_path, allow_ssh=False, market_cache=MarketMetaCache(fetcher=lambda tickers: {}))
    bot = BotWritingManyTies(path)
    bot.add(500, 500, 500)
    store.refresh_full()

    def instructions_of_a_refresh_after(new_rows: int) -> int:
        nonlocal instructions
        bot.add(new_rows, new_rows, new_rows)
        instructions = 0
        store.refresh_full()
        return instructions

    few_rows_on_a_small_table = instructions_of_a_refresh_after(5)
    many_rows = instructions_of_a_refresh_after(4000)
    few_rows_on_a_large_table = instructions_of_a_refresh_after(5)
    assert many_rows > 20 * few_rows_on_a_small_table
    assert few_rows_on_a_large_table < 1.2 * few_rows_on_a_small_table
    cache = MarketMetaCache(fetcher=lambda tickers: {})
    assert store._snapshot["sbe"] == collect_sbe_engines(path, tmp_path / "data" / "tape", cache)
