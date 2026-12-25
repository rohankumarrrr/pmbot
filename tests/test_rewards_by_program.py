import random
import sys

import pytest

from pmbot import lp, score
from pmbot.ledger.db import Ledger
from pmbot.web import collectors
from pmbot.web.readonly_db import open_readonly

NOW = 1_800_000_000
GRACE = lp.ACCRUAL_GRACE_S


def walk(periods, tickers, stamps):
    return [next((p for p in reversed(periods.get(t, [])) if p[0] <= ts <= p[1] + 600), None) for t, ts in zip(tickers, stamps)]


def build_ledger(path, programs, accruals):
    led = Ledger(path)
    led.insert_many("lp_programs", [{"mode": "demo", "ticker": t, "start_ts": s, "end_ts": e, "reward_day": 1.0} for t, s, e in programs])
    led.insert_many("lp_accruals", [{"mode": "demo", "ticker": t, "ts": ts, "usd": usd} for t, ts, usd in accruals])
    led.close()


def dashboard(path):
    with open_readonly(path) as db:
        return collectors._readonly_rewards_by_program(db, "demo")


def command_line(path):
    led = Ledger(path)
    try:
        return score.rewards_by_program(led, "demo")
    finally:
        led.close()


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr("time.time", lambda: float(NOW))


def random_case(rng):
    periods = {}
    for t in range(rng.randrange(4)):
        starts = sorted(rng.randrange(0, 6000, 100) for _ in range(rng.randrange(1, 12)))
        periods[f"T{t}"] = [(s, s + rng.choice((0, 100, 500, 1500, 9000))) for s in starts]
    edges = [e for pp in periods.values() for s, end in pp for e in (s - 1, s, end, end + GRACE, end + GRACE + 1)] or [0]
    n = rng.randrange(60)
    return periods, [f"T{rng.randrange(5)}" for _ in range(n)], [rng.choice(edges) for _ in range(n)]


def test_each_accrual_gets_the_last_started_period_that_covers_it():
    rng = random.Random(7)
    matched = 0
    for _ in range(1500):
        periods, tickers, stamps = random_case(rng)
        before = {t: list(pp) for t, pp in periods.items()}
        got = lp.match_accruals_to_periods(periods, tickers, stamps)
        assert got == walk(periods, tickers, stamps)
        assert periods == before
        matched += sum(p is not None for p in got)
    assert matched > 5000


def test_period_edges_ties_and_accruals_out_of_time_order():
    first, long, short = (1000, 2000), (1500, 90000), (3000, 4000)
    periods = {"A": [first, long, short], "TIED": [(1000, 5000), (1000, 3000)]}
    cases = [("A", 4000 + GRACE + 1, long), ("A", 999, None), ("A", 1000, first), ("A", 1500, long), ("A", 4000 + GRACE, short),
             ("A", 1499, first), ("A", 90000 + GRACE + 1, None), ("A", 90000 + GRACE, long), ("B", 1000, None),
             ("TIED", 3000, (1000, 3000)), ("TIED", 3000 + GRACE + 1, (1000, 5000))]
    assert lp.match_accruals_to_periods(periods, [c[0] for c in cases], [c[1] for c in cases]) == [c[2] for c in cases]
    assert lp.match_accruals_to_periods({}, [], []) == []


def test_both_reports_match_the_plain_walk_on_a_generated_ledger(tmp_path, monkeypatch):
    rng, path = random.Random(11), tmp_path / "ledger.sqlite"
    programs = {(f"T{rng.randrange(6)}", NOW - rng.randrange(0, 400_000, 300)): rng.choice((3600, 86400, 300_000)) for _ in range(400)}
    accruals = [(f"T{rng.randrange(8)}", NOW - rng.randrange(400_000), rng.random() / 7) for _ in range(3000)]
    build_ledger(path, [(t, s, s + length) for (t, s), length in programs.items()], accruals)
    fast = dashboard(path), command_line(path)
    for owner in (lp, collectors):
        monkeypatch.setattr(owner, "match_accruals_to_periods", walk)
    assert fast == (dashboard(path), command_line(path))
    assert fast[0]["programs_ended"] > 50 and fast[0]["programs_running"] > 50 and fast[0]["untracked"] > 0


ENDLESS_PERIOD = [("A", NOW - 5000, NOW - 1000), ("A", NOW - 3000, None)], [("A", NOW - 4000, 1.5), ("A", NOW - 2000, 0.25)]
MISSING_AMOUNT = [("A", NOW - 5000, NOW - 1000)], [("A", NOW - 4000, 1.5), ("A", NOW - 2000, None), ("GONE", NOW, None)]
ENDLESS_PERIOD_NEVER_REACHED = [("A", NOW - 9000, None), ("A", NOW - 5000, NOW - 1000)], [("A", NOW - 4000, 1.5)]


@pytest.mark.parametrize("ledger, payable", [(ENDLESS_PERIOD, 1.75), (MISSING_AMOUNT, 1.5), (ENDLESS_PERIOD_NEVER_REACHED, 1.5)])
def test_the_dashboard_skips_endless_periods_and_counts_missing_amounts_as_zero(tmp_path, ledger, payable):
    build_ledger(tmp_path / "ledger.sqlite", *ledger)
    assert dashboard(tmp_path / "ledger.sqlite")["payable_ended"] == payable


@pytest.mark.parametrize("ledger", [ENDLESS_PERIOD, MISSING_AMOUNT])
def test_pmbot_lp_refuses_endless_periods_and_missing_amounts(tmp_path, ledger):
    build_ledger(tmp_path / "ledger.sqlite", *ledger)
    with pytest.raises(TypeError):
        command_line(tmp_path / "ledger.sqlite")


def test_pmbot_lp_accepts_an_endless_period_that_no_accrual_reaches(tmp_path):
    build_ledger(tmp_path / "ledger.sqlite", *ENDLESS_PERIOD_NEVER_REACHED)
    assert command_line(tmp_path / "ledger.sqlite")["payable_ended"] == 1.5


def worst_case_ledger(shape, n):
    t0, step = NOW - 10_000_000, 1000
    if shape == "a new long period every cycle":
        periods = [(t0 + i * step, t0 + i * step + 5_000_000) for i in range(n)]
        stamps = [t0 + i * step for i in range(n)]
    elif shape == "all over long ago":
        periods = [(t0 + i * step, t0 + i * step + 100) for i in range(n)]
        stamps = [t0 + n * step + 5000 + i for i in range(n)]
    elif shape == "one long period under many short ones":
        periods = [(t0, NOW)] + [(t0 + i * step, t0 + i * step + 100) for i in range(1, n)]
        stamps = [t0 + n * step + 5000 + i for i in range(n)]
    elif shape == "each inside the one before":
        periods = [(t0 + i, NOW - i * step) for i in range(n)]
        stamps = [NOW - n * step // 2 + i for i in range(n)]
    return [("A", s, e) for s, e in periods], [("A", ts, 0.01) for ts in stamps]


def count_executed_bytecodes(fn, *args):
    count, mon, tool = 0, sys.monitoring, 4

    def executed(code, offset):
        nonlocal count
        count += 1

    mon.use_tool_id(tool, "count_executed_bytecodes")
    mon.register_callback(tool, mon.events.INSTRUCTION, executed)
    mon.set_events(tool, mon.events.INSTRUCTION)
    try:
        fn(*args)
    finally:
        mon.set_events(tool, 0)
        mon.register_callback(tool, mon.events.INSTRUCTION, None)
        mon.free_tool_id(tool)
    return count


@pytest.mark.parametrize("report", [dashboard, command_line])
@pytest.mark.parametrize("shape", ["a new long period every cycle", "all over long ago", "one long period under many short ones",
                                   "each inside the one before"])
def test_work_grows_with_the_ledger_and_not_with_its_square(tmp_path, report, shape):
    work = {}
    for n in (100, 400):
        path = tmp_path / f"{n}.sqlite"
        build_ledger(path, *worst_case_ledger(shape, n))
        work[n] = count_executed_bytecodes(report, path)
    linear_growth = 400 / 100
    assert work[100] > 5000
    assert work[400] / work[100] < 1.25 * linear_growth
