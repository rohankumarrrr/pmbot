from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import httpx
import pytest

from pmbot.engines import weather_anchor
from pmbot.engines.weather_anchor import DailyObservationSummary, MetarObservation, WeatherBracket, evaluate_weather_event
from pmbot.sbe_demo import select_weather_execution_candidates
from test_graceful_stop import FakeExchange, _demo_runner

STATION = weather_anchor.STATIONS_BY_ICAO["KNYC"]
DAY = dt.date(2026, 12, 4)
START, END = weather_anchor.climate_day_window_utc(DAY, STATION.lst_utc_offset_hours)
EVENT = "KXHIGHNY-26DEC04"
BRACKETS = {
    "dead": ("less", None, 48.0, 0.02, 0.04),
    "locked": ("greater", 45.0, None, 0.95, 0.97),
    "so far": ("between", 50.0, 51.0, 0.05, 0.07),
    "above": ("greater", 53.0, None, 0.80, 0.84),
    "favourite of the market": ("greater", 51.0, None, 0.93, 0.95),
}
LIKELY = WeatherBracket(f"{EVENT}-likely", EVENT, "KXHIGHNY", "high", "between", 50.0, 51.0, 0.80, 0.84)
HOURLY = [(START + h * 3600.0, 58.0) for h in range(24)]


def high(name):
    strike, floor, cap, bid, ask = BRACKETS[name]
    return WeatherBracket(f"{EVENT}-{name}", EVENT, "KXHIGHNY", "high", strike, floor, cap, bid, ask)


def report(hours_left, forecast, brackets=None, **seen):
    summary = DailyObservationSummary(**{
        "icao": "KNYC", "target_date": DAY, "observed_max_f": 50.0, "observed_min_f": 40.0, "latest_temp_f": 50.0,
        "latest_obs_ts": END - hours_left * 3600.0, "obs_count": 20, "has_24h_summary": False, "total_precip_in": 0.0, **seen})
    return evaluate_weather_event(
        brackets or [high(n) for n in BRACKETS], STATION, DAY, summary, now_ts=END - hours_left * 3600.0, forecast_hourly=forecast)


def signals(rep):
    return {s.ticker.removeprefix(f"{EVENT}-"): s for s in rep.signals}


@pytest.mark.parametrize("forecast", [(), HOURLY[:8]], ids=["fetch failed", "covers none of the hours left"])
@pytest.mark.parametrize("hours_left", [14.0, 1.5])
def test_without_a_forecast_the_high_so_far_is_not_taken_for_the_days_high(hours_left, forecast):
    rep = report(hours_left, forecast)
    got = signals(rep)
    for name in ("so far", "above", "favourite of the market"):
        assert got[name].fair_prob == high(name).mid and got[name].edge_vs_mid == 0.0
        assert got[name].favorite_side is None and not got[name].is_stale_quote
    assert rep.forecast_problem


def test_a_fetch_that_failed_in_the_last_hour_is_no_forecast_either():
    rep = report(0.4, ())
    assert signals(rep)["so far"].favorite_side is None and rep.forecast_problem


def test_brackets_the_day_has_already_settled_need_no_forecast():
    got = signals(report(5.0, ()))
    assert (got["dead"].fair_prob, got["dead"].favorite_side) == (0.0, "no")
    assert (got["locked"].fair_prob, got["locked"].favorite_side) == (1.0, "yes")


def test_a_forecast_with_no_hour_left_to_cover_still_means_the_day_is_done():
    rep = report(0.4, HOURLY)
    assert rep.forecast_rem_max_f is None and rep.forecast_problem is None
    assert signals(rep)["so far"].fair_prob > 0.99


def test_a_good_forecast_is_used_as_before():
    rep = report(14.0, HOURLY)
    assert signals(rep)["so far"].fair_prob < 0.01 < 0.9 < signals(rep)["above"].fair_prob
    assert rep.forecast_problem is None


def test_a_day_that_is_over_needs_no_forecast():
    assert report(0.0, ()).forecast_problem is None


def test_the_daily_low_waits_for_a_forecast_too():
    low = WeatherBracket("KXLOWTNYC-26DEC04-B40.5", "KXLOWTNYC-26DEC04", "KXLOWTNYC", "low", "between", 40.0, 41.0, 0.30, 0.34)
    (signal,) = report(9.0, (), [low]).signals
    assert signal.fair_prob == low.mid and signal.favorite_side is None


class Kalshi:
    def __init__(self, brackets):
        self.brackets = brackets

    def events(self, **_params):
        markets = [{"ticker": b.ticker, "status": "active", "strike_type": b.strike_type, "floor_strike": b.floor_strike,
                    "cap_strike": b.cap_strike, "yes_bid_dollars": f"{b.yes_bid:.4f}", "yes_ask_dollars": f"{b.yes_ask:.4f}",
                    "rules_primary": "", "close_time": ""} for b in self.brackets]
        return [{"event_ticker": EVENT, "markets": markets}]


@pytest.fixture
def weather_service_down(monkeypatch):
    now = END - 1.5 * 3600.0

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now, tz)

    monkeypatch.setattr(weather_anchor, "dt", SimpleNamespace(**{**vars(dt), "datetime": Clock}))
    monkeypatch.setattr(weather_anchor, "fetch_metar_observations", lambda icaos, **_k: {
        "KNYC": [MetarObservation("KNYC", now - h * 3600.0, 50.0) for h in range(1, 20)]})
    monkeypatch.setattr(weather_anchor, "fetch_nws_observations", lambda *_a, **_k: [])
    down = httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(503)))
    monkeypatch.setattr(weather_anchor.httpx, "Client", lambda **_k: down)


@pytest.mark.parametrize("brackets, may_quote", [
    ([LIKELY], set()),
    ([LIKELY, *map(high, BRACKETS)], {"dead", "locked"}),
])
def test_the_bot_quotes_only_settled_brackets_and_says_why(tmp_path, weather_service_down, monkeypatch, brackets, may_quote):
    async def scenario():
        runner = _demo_runner(tmp_path, FakeExchange(), weather_series=("KXHIGHNY",), weather_max_ladder_disagreement=None,
                              weather_max_quotes_per_event=4)
        runner.client = Kalshi(brackets)
        runner._fee_guard_ok = True
        runner.cfg.bankroll_usd = 1000.0
        runner._shard_balances = {0: 1000.0}
        runner._account_positions = {}
        stop = asyncio.Event()
        scan = weather_anchor.scan_live_weather
        monkeypatch.setattr(weather_anchor, "scan_live_weather", lambda *a, **k: (stop.set(), scan(*a, **k))[1])
        await runner._weather_loop(SimpleNamespace(connected=False), stop)
        events = runner.store.con.execute("SELECT kind, detail FROM sbe_demo_events WHERE kind LIKE 'weather%'").fetchall()
        placed = {o.ticker.removeprefix(f"{EVENT}-") for o in runner.live_orders.values()}
        runner.store.close()
        return placed, [tuple(e) for e in events]

    placed, events = asyncio.run(scenario())
    assert placed == may_quote
    ((kind, detail),) = events
    assert kind == "weather_forecast_missing" and "503" in json.loads(detail)["KNYC"]


@pytest.mark.parametrize("forecast, price", [((), None), ([(ts, 45.0) for ts, _ in HOURLY], 0.83)])
def test_a_likely_bracket_is_quoted_only_with_a_forecast(forecast, price):
    chosen = select_weather_execution_candidates([report(1.5, forecast, [LIKELY])])
    assert [p for _, side, p, _ in chosen if side == "yes"] == ([price] if price else [])
