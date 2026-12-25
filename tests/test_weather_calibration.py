from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import httpx
import pytest

from pmbot.engines.weather_calibration import (
    SettledWeatherMarket,
    cutoff_ts_for_horizon,
    evaluate_ensemble_calibration,
    infer_realized_temp_f,
    select_point_in_time_ensembles,
    select_point_in_time_market_mids,
)
from pmbot.kalshi.client import KalshiClient


def _setup_shadow_db(tmp_path) -> sqlite3.Connection:
    con = sqlite3.connect(tmp_path / "shadow.sqlite")
    con.executescript(
        """
        CREATE TABLE sbe_weather_ensembles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            icao TEXT NOT NULL,
            target_date TEXT NOT NULL,
            model TEXT NOT NULL,
            member_count INTEGER NOT NULL,
            mean_f REAL NOT NULL,
            std_f REAL NOT NULL,
            p10_f REAL NOT NULL,
            p50_f REAL NOT NULL,
            p90_f REAL NOT NULL,
            min_f REAL NOT NULL,
            max_f REAL NOT NULL,
            members_json TEXT NOT NULL
        );
        CREATE TABLE sbe_weather_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            ticker TEXT NOT NULL,
            event_ticker TEXT NOT NULL,
            icao TEXT NOT NULL,
            target_date TEXT NOT NULL,
            observed_max_f REAL,
            forecast_rem_max_f REAL,
            hard_state TEXT NOT NULL,
            fair_prob REAL NOT NULL,
            market_bid REAL,
            market_ask REAL,
            edge REAL NOT NULL,
            recommended_side TEXT,
            recommended_price REAL,
            is_favorite_maker INTEGER NOT NULL
        );
        """
    )
    return con


def test_point_in_time_selection_prevents_label_leakage(tmp_path):
    con = _setup_shadow_db(tmp_path)
    morning_cutoff = cutoff_ts_for_horizon("2026-12-14", "KBOS", "morning")
    # Insert one pre-cutoff snapshot (mean 59.0) and one post-cutoff afternoon snapshot (mean 65.0)
    pre_members = [58.0, 59.0, 60.0]
    post_members = [64.0, 65.0, 66.0]
    con.execute(
        "INSERT INTO sbe_weather_ensembles VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (morning_cutoff - 600, "KBOS", "2026-12-14", "ecmwf_ifs025", 3, 59.0, 1.0, 58.2, 59.0, 59.8, 58.0, 60.0, json.dumps(pre_members)),
    )
    con.execute(
        "INSERT INTO sbe_weather_ensembles VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (morning_cutoff + 3600, "KBOS", "2026-12-14", "ecmwf_ifs025", 3, 65.0, 1.0, 64.2, 65.0, 65.8, 64.0, 66.0, json.dumps(post_members)),
    )
    # Market mids: pre-cutoff mid = 0.60, post-cutoff afternoon mid = 0.98
    con.execute(
        "INSERT INTO sbe_weather_signals VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (morning_cutoff - 300, "KXHIGHTBOS-26DEC14-B59.5", "KXHIGHTBOS-26DEC14", "KBOS", "2026-12-14", 54.0, 59.0, "open", 0.65, 0.58, 0.62, 0.05, None, None, 0),
    )
    con.execute(
        "INSERT INTO sbe_weather_signals VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (morning_cutoff + 7200, "KXHIGHTBOS-26DEC14-B59.5", "KXHIGHTBOS-26DEC14", "KBOS", "2026-12-14", 59.0, 59.0, "open", 0.98, 0.97, 0.99, 0.0, None, None, 1),
    )
    con.commit()

    snaps = select_point_in_time_ensembles(con, "morning", max_target_date="2026-12-14")
    mids = select_point_in_time_market_mids(con, "morning", max_target_date="2026-12-14")
    con.close()

    assert snaps[("KBOS", "2026-12-14", "ecmwf_ifs025")].mean_f == pytest.approx(59.0)
    assert mids["KXHIGHTBOS-26DEC14-B59.5"] == pytest.approx(0.60)


def test_evaluate_ensemble_calibration_detects_underdispersion_and_brier_edge(tmp_path):
    con = _setup_shadow_db(tmp_path)
    t_pre = cutoff_ts_for_horizon("2026-12-14", "KBOS", "morning") - 300
    # Physics model: accurate mean 59.2, realistic std ~1.5
    ifs = [57.2, 58.2, 59.2, 60.2, 61.2]
    # AI model: tight under-dispersed spread std ~0.2 centered at 61.5 (2.5F warm bias vs 59.0 actual)
    aifs = [61.3, 61.4, 61.5, 61.6, 61.7]
    for model, vals, mu, sd, p10, p50, p90 in [
        ("ecmwf_ifs025", ifs, 59.2, 1.58, 57.6, 59.2, 60.8),
        ("ecmwf_aifs025", aifs, 61.5, 0.16, 61.34, 61.5, 61.66),
    ]:
        con.execute(
            "INSERT INTO sbe_weather_ensembles VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t_pre, "KBOS", "2026-12-14", model, len(vals), mu, sd, p10, p50, p90, min(vals), max(vals), json.dumps(vals)),
        )
    con.commit()
    snaps = select_point_in_time_ensembles(con, "morning")
    con.close()

    markets = [
        SettledWeatherMarket("KXHIGHTBOS-26DEC14-B59.5", "KXHIGHTBOS-26DEC14", "KBOS", "2026-12-14", "between", 59.0, 60.0, "yes"),
        SettledWeatherMarket("KXHIGHTBOS-26DEC14-B61.5", "KXHIGHTBOS-26DEC14", "KBOS", "2026-12-14", "between", 61.0, 62.0, "no"),
    ]
    assert infer_realized_temp_f(markets, observed_max_f=59.0) == pytest.approx(59.0)
    assert infer_realized_temp_f(markets, observed_max_f=None) == pytest.approx(59.5)

    summaries, station_cals = evaluate_ensemble_calibration(
        snaps,
        markets,
        horizon="morning",
        market_mids={"KXHIGHTBOS-26DEC14-B59.5": 0.40, "KXHIGHTBOS-26DEC14-B61.5": 0.40},
        observed_maxes={("KBOS", "2026-12-14"): 59.0},
    )
    by_m = {s.model: s for s in summaries}
    assert "ecmwf_ifs025" in by_m and "ecmwf_aifs025" in by_m and "grand_ensemble" in by_m
    # AIFS is severely under-dispersed (spread_skill_ratio << 1.0) and missed its 80% PI
    assert by_m["ecmwf_aifs025"].spread_skill_ratio < 0.2
    assert by_m["ecmwf_aifs025"].pi80_coverage == 0.0
    # IFS beats both AIFS and the 0.40 market mid on Brier score
    assert by_m["ecmwf_ifs025"].brier_model_matched < by_m["ecmwf_aifs025"].brier_model_matched
    assert by_m["ecmwf_ifs025"].brier_diff_vs_market < 0.0
    # Models disagreed by 2.3F > 2.0F threshold so grand_consensus should be absent
    assert "grand_consensus" not in by_m
    assert "KBOS" in station_cals and station_cals["KBOS"].samples == 1


def _calibration_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "calibrate_weather_ensembles.py"
    spec = importlib.util.spec_from_file_location("calibrate_weather_ensembles", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_load_or_fetch_settled_markets_falls_back_to_historical_endpoint(tmp_path):
    mod = _calibration_script()
    con = _setup_shadow_db(tmp_path)
    t_pre = cutoff_ts_for_horizon("2026-10-01", "KNYC", "morning") - 300
    con.execute(
        "INSERT INTO sbe_weather_ensembles VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (t_pre, "KNYC", "2026-10-01", "ecmwf_ifs025", 3, 76.0, 1.0, 75.0, 76.0, 77.0, 75.0, 77.0, json.dumps([75.0, 76.0, 77.0])),
    )
    con.execute(
        "INSERT INTO sbe_weather_signals VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (t_pre, "KXHIGHNY-26OCT01-T82", "KXHIGHNY-26OCT01", "KNYC", "2026-10-01", 70.0, 76.0, "open", 0.05, 0.01, 0.02, 0.03, None, None, 0),
    )
    con.commit()

    seen_urls: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "/historical/markets?" in seen_urls[-1]:
            return httpx.Response(200, json={
                "markets": [
                    {
                        "ticker": "KXHIGHNY-26OCT01-T82",
                        "strike_type": "greater",
                        "floor_strike": 82.0,
                        "cap_strike": None,
                        "result": "no",
                    },
                    {
                        "ticker": "KXHIGHNY-26OCT01-B76.5",
                        "strike_type": "between",
                        "floor_strike": 76.0,
                        "cap_strike": 77.0,
                        "result": "yes",
                    },
                ]
            })
        return httpx.Response(200, json={"markets": []})

    cache_path = tmp_path / "cache.json"
    settled, not_fetched = mod._load_or_fetch_settled_markets(
        con,
        cache_path,
        max_target_date="2026-10-01",
        client=KalshiClient("https://fake.exchange", max_rps=1e9, transport=httpx.MockTransport(answer)),
    )
    con.close()

    assert not_fetched == []
    assert len(seen_urls) == 2
    assert "/markets?event_ticker=KXHIGHNY-26OCT01" in seen_urls[0]
    assert "/historical/markets?event_ticker=KXHIGHNY-26OCT01" in seen_urls[1]
    assert [m.ticker for m in settled] == ["KXHIGHNY-26OCT01-T82", "KXHIGHNY-26OCT01-B76.5"]
    assert settled[1].result == "yes"
    cached = json.loads(cache_path.read_text())
    assert len(cached["KXHIGHNY-26OCT01"]) == 2


@pytest.mark.parametrize("as_json", [False, True])
def test_calibration_report_names_the_events_it_could_not_download(tmp_path, monkeypatch, capsys, as_json):
    mod = _calibration_script()
    con = _setup_shadow_db(tmp_path)
    con.execute(
        "INSERT INTO sbe_weather_ensembles VALUES (NULL,1,'KNYC','2026-10-01','ecmwf_ifs025',1,76,1,75,76,77,75,77,'[76.0]')")
    for event in ("KXHIGHNY-26OCT01", "KXHIGHNY-26OCT02", "KXHIGHNY-26OCT03"):
        con.execute(
            "INSERT INTO sbe_weather_signals VALUES (NULL,1,?,?,'KNYC',?,70,76,'open',0.05,0.01,0.02,0.03,NULL,NULL,0)",
            (f"{event}-T82", event, f"2026-10-0{event[-1]}"))
    con.commit()
    con.close()

    def answer(request: httpx.Request) -> httpx.Response:
        event = request.url.params["event_ticker"]
        if event == "KXHIGHNY-26OCT02" and "historical" not in request.url.path:
            return httpx.Response(429)
        settled = {"ticker": f"{event}-T82", "strike_type": "greater", "floor_strike": 82.0, "cap_strike": None, "result": "no"}
        return httpx.Response(200, json={"markets": [settled] if event == "KXHIGHNY-26OCT01" else []})

    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(mod, "KalshiClient", lambda **kw: KalshiClient(
        "https://fake.exchange", transport=httpx.MockTransport(answer), **{**kw, "max_rps": 1e9}))
    monkeypatch.setattr(sys, "argv", [
        "calibrate", "--db", str(tmp_path / "shadow.sqlite"), "--cache", str(tmp_path / "cache.json"),
        "--max-date", "2026-10-03", *(["--json"] if as_json else [])])
    mod.main()
    printed = capsys.readouterr().out
    if as_json:
        assert json.loads(printed)["events_not_fetched"] == ["KXHIGHNY-26OCT02"]
        assert json.loads(printed)["settled_markets"] == 1
    else:
        assert "INCOMPLETE: 1 events could not be downloaded" in printed and "KXHIGHNY-26OCT02" in printed
    assert list(json.loads((tmp_path / "cache.json").read_text())) == ["KXHIGHNY-26OCT01"]


@pytest.mark.parametrize("strike_type, floor, cap, observed, realized", [
    ("between", 73.0, 74.0, 72.5, 73.0),
    ("between", 73.0, 74.0, 74.5, 74.0),
    ("between", 73.0, 74.0, 73.4, 73.0),
    ("greater", 72.0, None, 72.5, 73.0),
    ("less", None, 73.0, 72.5, 72.0),
])
def test_a_half_degree_high_is_read_as_a_temperature_inside_the_winning_bracket(strike_type, floor, cap, observed, realized):
    won = SettledWeatherMarket("KXHIGHNY-26OCT01-X", "KXHIGHNY-26OCT01", "KNYC", "2026-10-01", strike_type, floor, cap, "yes")
    assert infer_realized_temp_f([won], observed) == realized


def test_a_half_degree_high_with_no_winning_bracket_rounds_up():
    assert infer_realized_temp_f([], 72.5) == 73.0
