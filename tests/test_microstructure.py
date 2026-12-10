from __future__ import annotations

import datetime as dt
import math

import pytest

from pmbot.engines.crypto_pricer import TickBuffer, bipower_jump_stats, is_pin_risk, pin_risk_zscore
from pmbot.engines.weather_anchor import (
    STATIONS_BY_ICAO,
    ensemble_bracket_prob,
    parse_open_meteo_ensemble,
)
from pmbot.microstructure import (
    SignedFlowVPIN,
    cross_strike_consistency,
    linear_reservation_price,
    logit,
    logit_reservation_price,
    project_monotone_decreasing,
    project_simplex,
    sigmoid,
)
from pmbot.sbe_shadow import ShadowStore


def test_logit_reservation_compresses_at_boundaries():
    assert sigmoid(logit(0.37)) == pytest.approx(0.37, rel=1e-9)

    # Match slope at p=0.50: gamma_logit = 4 * gamma_linear
    gamma_lin = 0.001
    gamma_log = 4.0 * gamma_lin

    mid_lin = abs(linear_reservation_price(0.50, 50.0, gamma_linear=gamma_lin) - 0.50)
    mid_log = abs(logit_reservation_price(0.50, 50.0, gamma=gamma_log) - 0.50)
    assert mid_log == pytest.approx(mid_lin, abs=0.002)

    # Near 0.10 tail, logit shift scales by ~4*p*(1-p) = 0.36x of linear shift
    tail_lin = abs(linear_reservation_price(0.10, 50.0, gamma_linear=gamma_lin) - 0.10)
    tail_log = abs(logit_reservation_price(0.10, 50.0, gamma=gamma_log) - 0.10)
    assert tail_log < 0.45 * tail_lin
    assert 0.0 < logit_reservation_price(0.05, 500.0, gamma=0.01) < 0.05


def test_signed_flow_vpin_bucket_splitting_and_directional_toxicity():
    vpin = SignedFlowVPIN(bucket_volume=50.0, window_buckets=4)
    assert vpin.vpin is None
    assert not vpin.ready

    # One large 125-contract NO sweep completes 2 pure-NO buckets + 25 carry-over
    v = vpin.update("no", 125.0)
    assert vpin.completed_buckets == 2
    assert v == pytest.approx(1.0)
    assert vpin.signed_imbalance == pytest.approx(-1.0)
    assert not vpin.toxic_for_side("yes", vpin_threshold=0.70)  # needs 4 buckets by default

    # Complete 2 more NO-heavy buckets
    vpin.update("no", 75.0)
    vpin.update("yes", 5.0)
    vpin.update("no", 45.0)
    assert vpin.ready
    assert vpin.vpin is not None and vpin.vpin > 0.90
    # Aggressive NO flow runs over passive YES bids, NOT passive NO bids
    assert vpin.toxic_for_side("yes", vpin_threshold=0.70) is True
    assert vpin.toxic_for_side("no", vpin_threshold=0.70) is False

    # Balanced flow lowers VPIN
    for _ in range(4):
        vpin.update("yes", 25.0)
        vpin.update("no", 25.0)
    assert vpin.vpin == pytest.approx(0.0)
    assert vpin.toxic_for_side("yes", vpin_threshold=0.50) is False


def test_pava_monotone_and_simplex_projections():
    # Already monotone stays exact
    mono = project_monotone_decreasing([0.90, 0.70, 0.40, 0.10])
    assert mono == pytest.approx([0.90, 0.70, 0.40, 0.10])

    # Violation at index 1-2 (0.40 < 0.60) pools to 0.50
    c_dec = cross_strike_consistency([0.90, 0.40, 0.60, 0.10], mode="decreasing")
    assert list(c_dec.projected_probs) == pytest.approx([0.90, 0.50, 0.50, 0.10])
    assert c_dec.max_abs_violation == pytest.approx(0.10)

    # Simplex projection sums strictly to 1.0 and preserves non-negativity
    c_sim = cross_strike_consistency([0.40, 0.35, 0.30, 0.15], mode="simplex")
    assert sum(c_sim.projected_probs) == pytest.approx(1.0, abs=1e-9)
    assert all(p >= 0.0 for p in c_sim.projected_probs)
    assert c_sim.raw_sum == pytest.approx(1.20)
    assert project_simplex([0.0, 0.0, 0.0]) == pytest.approx([1 / 3, 1 / 3, 1 / 3])


def test_crypto_bipower_jump_stats_and_pin_risk():
    # Smooth alternating steady move -> minimal jump share
    steady = [100.0 * math.exp(0.0005 * (1 if i % 2 == 0 else -1)) for i in range(40)]
    res_steady = bipower_jump_stats(steady)
    assert res_steady is not None
    assert res_steady[0] < 0.10

    # Single massive discontinuous jump amid quiet ticks -> high bipower jump share
    jumpy = [100.0 + (0.01 * (i % 2)) for i in range(20)] + [105.0 + (0.01 * (i % 2)) for i in range(20)]
    res_jump = bipower_jump_stats(jumpy)
    assert res_jump is not None
    assert res_jump[0] > 0.70

    # TickBuffer jump_stats catches short-window vol burst over long baseline
    buf = TickBuffer("ETHUSD_RTI", window_sec=1200.0)
    for t in range(0, 900):
        buf.push(float(t), 2000.0 + (0.2 if t % 2 == 0 else -0.2))
    # Sudden jump burst in final 20 seconds
    p = 2000.0
    for t in range(900, 925):
        p += 8.0 if t == 915 else (0.2 if t % 2 == 0 else -0.2)
        buf.push(float(t), p)
    js = buf.jump_stats(short_sec=30.0, long_sec=900.0)
    assert js is not None
    assert js.rv_ratio is not None and js.rv_ratio > 2.0
    assert js.jump_share > 0.50

    # Pin risk: near strike + < 15 min => True; far away or long tau => False
    assert is_pin_risk(100.0, 100.1, 600.0, 0.80, max_tau_sec=900.0, max_abs_z=1.25) is True
    assert is_pin_risk(100.0, 100.1, 3600.0, 0.80, max_tau_sec=900.0, max_abs_z=1.25) is False
    assert is_pin_risk(100.0, 110.0, 600.0, 0.80, max_tau_sec=900.0, max_abs_z=1.25) is False
    assert pin_risk_zscore(100.0, 100.0, 600.0, 0.80) == pytest.approx(0.0)


def test_open_meteo_ensemble_parsing_pricing_and_store(tmp_path):
    stations = [STATIONS_BY_ICAO["KNYC"], STATIONS_BY_ICAO["KMDW"]]
    payload = [
        {
            "daily": {
                "time": ["2026-12-10", "2026-12-11"],
                "temperature_2m_max": [48.0, 50.0],
                "temperature_2m_max_member01": [46.0, 49.0],
                "temperature_2m_max_member02": [50.0, 53.0],
            }
        },
        {
            "daily": {
                "time": ["2026-12-10"],
                "temperature_2m_max": [32.0],
                "temperature_2m_max_member01": [30.0],
                "temperature_2m_max_member02": [34.0],
            }
        },
    ]
    rows = parse_open_meteo_ensemble(payload, stations, fetched_ts=1796900000.0)
    assert len(rows) == 3
    assert rows[0].icao == "KNYC"
    assert rows[0].target_date == dt.date(2026, 12, 10)
    assert rows[0].member_count == 3
    assert rows[0].mean_f == pytest.approx(48.0)
    assert rows[0].p50_f == pytest.approx(48.0)

    # Disjoint exhaustive partition over brackets sums cleanly to 1.0
    members = rows[0].members_f
    p_low = ensemble_bracket_prob(members, "less", None, 47.0)
    p_mid = ensemble_bracket_prob(members, "between", 47.0, 49.0)
    p_high = ensemble_bracket_prob(members, "greater", 49.0, None)
    assert p_low + p_mid + p_high == pytest.approx(1.0, abs=1e-6)

    # Positive warm bias shifts distribution colder -> lowers P(> 49)
    p_high_debiased = ensemble_bracket_prob(members, "greater", 49.0, None, bias_f=3.0)
    assert p_high_debiased < p_high

    # Store persistence round-trip
    store = ShadowStore(tmp_path / "shadow.sqlite")
    try:
        for r in rows:
            store.insert_weather_ensemble(r)
        store.commit()
        saved = store.con.execute("SELECT COUNT(*) FROM sbe_weather_ensembles").fetchone()[0]
        assert saved == 3
    finally:
        store.close()
