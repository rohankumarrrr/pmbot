from __future__ import annotations

import json
import sqlite3

import pytest

from pmbot.engines.weather_calibration import (
    SettledWeatherMarket,
    cutoff_ts_for_horizon,
    evaluate_ensemble_calibration,
    infer_realized_temp_f,
    select_point_in_time_ensembles,
    select_point_in_time_market_mids,
)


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


def test_load_or_fetch_settled_markets_falls_back_to_historical_endpoint(tmp_path):
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "calibrate_weather_ensembles.py"
    spec = importlib.util.spec_from_file_location("calibrate_weather_ensembles", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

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

    def fake_fetch(url: str) -> dict:
        seen_urls.append(url)
        if "/historical/markets?" in url:
            return {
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
            }
        return {"markets": []}

    cache_path = tmp_path / "cache.json"
    settled = mod._load_or_fetch_settled_markets(
        con,
        cache_path,
        max_target_date="2026-10-01",
        fetch_json=fake_fetch,
    )
    con.close()

    assert len(seen_urls) == 2
    assert "/markets?event_ticker=KXHIGHNY-26OCT01" in seen_urls[0]
    assert "/historical/markets?event_ticker=KXHIGHNY-26OCT01" in seen_urls[1]
    assert [m.ticker for m in settled] == ["KXHIGHNY-26OCT01-T82", "KXHIGHNY-26OCT01-B76.5"]
    assert settled[1].result == "yes"
    cached = json.loads(cache_path.read_text())
    assert len(cached["KXHIGHNY-26OCT01"]) == 2
