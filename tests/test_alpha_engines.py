from __future__ import annotations

import datetime as dt
import itertools
import math

import pytest

from pmbot.engines import (
    CryptoMarketQuote,
    DailyObservationSummary,
    LegQuote,
    MetarObservation,
    RFQ_OUTCOME_LOSS,
    RFQ_OUTCOME_TIE,
    RFQ_OUTCOME_WIN,
    RfqAcceptedEvent,
    RfqCreatedEvent,
    RfqDeletedEvent,
    RfqPricerConfig,
    RfqRequest,
    RfqSettlementEvent,
    RfqShadowTracker,
    STATIONS_BY_ICAO,
    TickBuffer,
    WeatherBracket,
    YEAR_SEC,
    bracket_fair_probability,
    celsius_to_fahrenheit,
    check_independence,
    check_leg_book_emptied,
    check_strike_consistency,
    climate_day_window_utc,
    combo_win_probability,
    compute_fair_value_bounds,
    delta_cancel_threshold_usd,
    digital_call_prob,
    digital_delta,
    digital_range_prob,
    evaluate_hard_bound,
    evaluate_weather_event,
    extract_crypto_hour_key,
    extract_game_key,
    extract_window_key,
    generate_rfq_quote,
    implied_vol_digital,
    match_rfq_trades,
    parse_event_date,
    parse_metar_remarks,
    poisson_binomial_at_least,
    poisson_binomial_pmf,
    price_twap_settlement,
    realized_vol_from_closes,
    resolve_station,
    summarize_climate_day,
    twap_full_average_variance,
    twap_remaining_average_variance,
    validate_rfq_quote,
)
from pmbot.kalshi.fees import fee_per_contract, order_fee


def _brute_force_at_least(probs: list[float], min_wins: int) -> float:
    total = 0.0
    for outcomes in itertools.product((0, 1), repeat=len(probs)):
        if sum(outcomes) >= min_wins:
            p = 1.0
            for flag, prob in zip(outcomes, probs):
                p *= prob if flag else (1.0 - prob)
            total += p
    return total


def _independent_legs() -> list[LegQuote]:
    return [
        LegQuote("KXHIGHNY-26DEC04-B58.5", "KXHIGHNY-26DEC04", "Climate", "yes", 0.52, 0.54, 500.0),
        LegQuote("KXBTCD-26DEC0417-T50000", "KXBTCD-26DEC0417", "Crypto", "yes", 0.62, 0.64, 400.0),
        LegQuote("KXFED-26DEC-T425", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 300.0),
    ]


def test_poisson_binomial_matches_brute_force_enumeration() -> None:
    cases = [
        [0.15, 0.62, 0.88],
        [0.12, 0.34, 0.56, 0.78],
        [0.05, 0.25, 0.50, 0.73, 0.91],
        [0.10, 0.22, 0.41, 0.63, 0.77, 0.94],
    ]
    for probs in cases:
        pmf = poisson_binomial_pmf(probs)
        assert len(pmf) == len(probs) + 1
        assert math.isclose(sum(pmf), 1.0, abs_tol=1e-12)
        for allowed_misses in range(len(probs)):
            required = len(probs) - allowed_misses
            expected = _brute_force_at_least(probs, required)
            actual = combo_win_probability(probs, allowed_misses)
            assert math.isclose(actual, expected, abs_tol=1e-12)
            assert math.isclose(poisson_binomial_at_least(probs, required), expected, abs_tol=1e-12)
        assert math.isclose(combo_win_probability(probs, 0), math.prod(probs), abs_tol=1e-12)


def test_rfq_independence_filter_catches_correlation_and_missing_misses() -> None:
    legs = _independent_legs()
    clean = check_independence(legs, allowed_leg_misses=0, require_distinct_categories=True)
    assert clean.accepted is True
    assert clean.correlation_risk is False
    assert clean.reasons == ()

    missing_misses = check_independence(legs, allowed_leg_misses=None)
    assert missing_misses.accepted is False
    assert "missing_allowed_leg_misses" in missing_misses.reasons

    same_event = [
        LegQuote("KXHIGHNY-26DEC04-B58.5", "KXHIGHNY-26DEC04", "Climate", "yes", 0.50, 0.52, 100.0),
        LegQuote("KXHIGHNY-26DEC04-B60.5", "KXHIGHNY-26DEC04", "Climate", "no", 0.80, 0.82, 100.0),
    ]
    ev_check = check_independence(same_event, allowed_leg_misses=0)
    assert ev_check.accepted is False
    assert ev_check.correlation_risk is True
    assert "duplicate_event_ticker" in ev_check.reasons

    same_game = [
        LegQuote("KXNFLGAME-26DEC03KCLAR-KC", "KXNFLGAME-26DEC03KCLAR", "Sports", "yes", 0.55, 0.57, 200.0),
        LegQuote("KXNFLSPREAD-26DEC03KCLAR-KC3", "KXNFLSPREAD-26DEC03KCLAR", "Sports", "yes", 0.45, 0.47, 200.0),
    ]
    assert extract_game_key("KXNFLGAME-26DEC03KCLAR") == "26DEC03KCLAR"
    assert extract_game_key("KXNFLSPREAD-26DEC03KCLAR") == "26DEC03KCLAR"
    assert extract_game_key("KXHIGHNY-26DEC04") is None
    game_check = check_independence(same_game, allowed_leg_misses=0)
    assert game_check.accepted is False
    assert game_check.correlation_risk is True
    assert "same_game_correlation" in game_check.reasons

    same_category = [
        LegQuote("KXHIGHNY-26DEC04-B58.5", "KXHIGHNY-26DEC04", "Climate", "yes", 0.50, 0.52, 100.0),
        LegQuote("KXHIGHMIA-26DEC04-B82.5", "KXHIGHMIA-26DEC04", "Climate", "yes", 0.48, 0.50, 100.0),
    ]
    assert check_independence(same_category, 0, require_distinct_categories=False).accepted is True
    cat_strict = check_independence(same_category, 0, require_distinct_categories=True)
    assert cat_strict.accepted is False
    assert "duplicate_category" in cat_strict.reasons

    req_sgp = RfqRequest("rfq-sgp", same_game, allowed_leg_misses=0, contracts=5)
    assert generate_rfq_quote(req_sgp).should_quote is False
    override_cfg = RfqPricerConfig(allow_correlated_override=True, bankroll_usd=500.0)
    assert generate_rfq_quote(req_sgp, override_cfg).should_quote is True

    req_none = RfqRequest("rfq-none", legs, allowed_leg_misses=None, contracts=5)
    assert generate_rfq_quote(req_none, override_cfg).should_quote is False


def test_rfq_same_window_15m_correlation_filter() -> None:
    assert extract_window_key("KXBTC15M-26DEC160245") == "26DEC160245"
    assert extract_window_key("KXSOL15M-26DEC160245") == "26DEC160245"
    assert extract_window_key("KXBTCD-26DEC1603") is None
    assert extract_window_key("KXNFLGAME-26DEC17SFLAC") is None
    assert extract_window_key("KXBTC15M") is None

    same_window = [
        LegQuote("KXBTC15M-26DEC160245-45", "KXBTC15M-26DEC160245", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXSOL15M-26DEC160245-45", "KXSOL15M-26DEC160245", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    win_check = check_independence(same_window, allowed_leg_misses=0)
    assert win_check.accepted is False
    assert win_check.correlation_risk is True
    assert "same_window_correlation" in win_check.reasons

    req_same = RfqRequest("rfq-15m-same", same_window, allowed_leg_misses=0, contracts=5)
    d_same = generate_rfq_quote(req_same)
    assert d_same.should_quote is False
    assert "same_window_correlation" in d_same.rejection_reasons

    diff_windows = [
        LegQuote("KXBTC15M-26DEC160245-45", "KXBTC15M-26DEC160245", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXSOL15M-26DEC160300-00", "KXSOL15M-26DEC160300", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    diff_check = check_independence(diff_windows, allowed_leg_misses=0)
    assert diff_check.accepted is True
    assert diff_check.correlation_risk is False
    assert generate_rfq_quote(RfqRequest("rfq-15m-diff", diff_windows, allowed_leg_misses=0, contracts=5)).should_quote is True

    mixed_sports = [
        LegQuote("KXBTC15M-26DEC160245-45", "KXBTC15M-26DEC160245", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXNFLGAME-26DEC17SFLAC-SF", "KXNFLGAME-26DEC17SFLAC", "Sports", "yes", 0.55, 0.57, 200.0),
    ]
    mixed_check = check_independence(mixed_sports, allowed_leg_misses=0)
    assert mixed_check.accepted is True
    assert mixed_check.correlation_risk is False
    assert generate_rfq_quote(RfqRequest("rfq-15m-sports", mixed_sports, allowed_leg_misses=0, contracts=5)).should_quote is True

    hourly_same_time = [
        LegQuote("KXBTCD-26DEC1603-T50000", "KXBTCD-26DEC1603", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXETHD-26DEC1603-T2500", "KXETHD-26DEC1603", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    hourly_check = check_independence(hourly_same_time, allowed_leg_misses=0)
    assert hourly_check.accepted is False
    assert hourly_check.correlation_risk is True
    assert "same_hour_crypto_correlation" in hourly_check.reasons


def test_rfq_same_hour_crypto_correlation_filter() -> None:
    assert extract_crypto_hour_key("KXBTCD-26DEC1807", "Crypto") == "26DEC1807"
    assert extract_crypto_hour_key("KXETH15M-26DEC180700", "Crypto") == "26DEC1807"
    assert extract_crypto_hour_key("KXBTC15M-26DEC180615", "Crypto") == "26DEC1806"
    assert extract_crypto_hour_key("KXETH15M-26DEC180645", "Crypto") == "26DEC1806"
    assert extract_crypto_hour_key("KXGOLD15M-26DEC180615", "Commodities") is None
    assert extract_crypto_hour_key("KXEURUSD15M-26DEC180645", "Financials") is None
    assert extract_crypto_hour_key("KXNFLGAME-26DEC17SFLAC", "Sports") is None
    assert extract_crypto_hour_key("KXBTCD-26DEC18", "Crypto") is None
    assert extract_crypto_hour_key("KXBTCD", "Crypto") is None

    hourly_pair = [
        LegQuote("KXBTCD-26DEC1807-T50000", "KXBTCD-26DEC1807", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXETHD-26DEC1807-T2500", "KXETHD-26DEC1807", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    c_hourly = check_independence(hourly_pair, allowed_leg_misses=0)
    assert c_hourly.accepted is False
    assert c_hourly.correlation_risk is True
    assert "same_hour_crypto_correlation" in c_hourly.reasons
    assert "same_window_correlation" not in c_hourly.reasons
    d_hourly = generate_rfq_quote(RfqRequest("rfq-hr-pair", hourly_pair, allowed_leg_misses=0, contracts=5))
    assert d_hourly.should_quote is False
    assert "same_hour_crypto_correlation" in d_hourly.rejection_reasons

    mixed_hourly_15m = [
        LegQuote("KXBTCD-26DEC1807-T50000", "KXBTCD-26DEC1807", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXETH15M-26DEC180700-00", "KXETH15M-26DEC180700", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    c_mixed = check_independence(mixed_hourly_15m, allowed_leg_misses=0)
    assert c_mixed.accepted is False
    assert c_mixed.correlation_risk is True
    assert "same_hour_crypto_correlation" in c_mixed.reasons
    d_mixed = generate_rfq_quote(RfqRequest("rfq-hr-15m", mixed_hourly_15m, allowed_leg_misses=0, contracts=5))
    assert d_mixed.should_quote is False
    assert "same_hour_crypto_correlation" in d_mixed.rejection_reasons

    diff_15m_same_hour = [
        LegQuote("KXBTC15M-26DEC180615-15", "KXBTC15M-26DEC180615", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXETH15M-26DEC180645-45", "KXETH15M-26DEC180645", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    c_diff_15m = check_independence(diff_15m_same_hour, allowed_leg_misses=0)
    assert c_diff_15m.accepted is False
    assert c_diff_15m.correlation_risk is True
    assert "same_hour_crypto_correlation" in c_diff_15m.reasons
    assert "same_window_correlation" not in c_diff_15m.reasons
    d_diff_15m = generate_rfq_quote(RfqRequest("rfq-15m-same-hr", diff_15m_same_hour, allowed_leg_misses=0, contracts=5))
    assert d_diff_15m.should_quote is False
    assert "same_hour_crypto_correlation" in d_diff_15m.rejection_reasons

    same_15m_crypto = [
        LegQuote("KXBTC15M-26DEC180645-45", "KXBTC15M-26DEC180645", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXETH15M-26DEC180645-45", "KXETH15M-26DEC180645", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    c_both = check_independence(same_15m_crypto, allowed_leg_misses=0)
    assert c_both.accepted is False
    assert c_both.correlation_risk is True
    assert "same_window_correlation" in c_both.reasons
    assert "same_hour_crypto_correlation" in c_both.reasons

    diff_hours = [
        LegQuote("KXBTCD-26DEC1807-T50000", "KXBTCD-26DEC1807", "Crypto", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXETHD-26DEC1808-T2500", "KXETHD-26DEC1808", "Crypto", "yes", 0.48, 0.50, 200.0),
    ]
    c_diff_hr = check_independence(diff_hours, allowed_leg_misses=0)
    assert c_diff_hr.accepted is True
    assert c_diff_hr.correlation_risk is False
    assert generate_rfq_quote(RfqRequest("rfq-diff-hr", diff_hours, allowed_leg_misses=0, contracts=5)).should_quote is True

    non_crypto_15m_diff_win = [
        LegQuote("KXGOLD15M-26DEC180615-15", "KXGOLD15M-26DEC180615", "Commodities", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXEURUSD15M-26DEC180645-45", "KXEURUSD15M-26DEC180645", "Financials", "yes", 0.48, 0.50, 200.0),
    ]
    c_non_crypto = check_independence(non_crypto_15m_diff_win, allowed_leg_misses=0)
    assert c_non_crypto.accepted is True
    assert c_non_crypto.correlation_risk is False
    assert generate_rfq_quote(RfqRequest("rfq-noncrypto-diff", non_crypto_15m_diff_win, allowed_leg_misses=0, contracts=5)).should_quote is True

    non_crypto_15m_same_win = [
        LegQuote("KXGOLD15M-26DEC180615-15", "KXGOLD15M-26DEC180615", "Commodities", "yes", 0.52, 0.54, 200.0),
        LegQuote("KXEURUSD15M-26DEC180615-15", "KXEURUSD15M-26DEC180615", "Financials", "yes", 0.48, 0.50, 200.0),
    ]
    c_non_crypto_same = check_independence(non_crypto_15m_same_win, allowed_leg_misses=0)
    assert c_non_crypto_same.accepted is False
    assert "same_window_correlation" in c_non_crypto_same.reasons
    assert "same_hour_crypto_correlation" not in c_non_crypto_same.reasons


def test_rfq_per_game_exposure_cap_and_lifecycle() -> None:
    from pmbot.engines import (
        GameExposureTracker,
        extract_sports_game_key,
        rfq_quote_max_loss_usd,
    )

    assert extract_sports_game_key("KXNCAAFSPREAD-26DEC18INDBYU", "Sports") == "26DEC18INDBYU"
    assert extract_sports_game_key("KXNBARACE-26DEC18CHISAS-10", "Sports") == "26DEC18CHISAS"
    assert extract_sports_game_key("KXBUNDESLIGATOTAL-26DEC19M05KOE", "Sports") == "26DEC19M05KOE"
    assert extract_sports_game_key("KXBTCD-26DEC1807", "Crypto") is None
    assert extract_sports_game_key("KXHIGHNY-26DEC18", "Climate and Weather") is None
    assert RfqPricerConfig().max_bankroll_pct_per_game == pytest.approx(0.10)

    cfg = RfqPricerConfig(
        bankroll_usd=500.0,
        max_notional_per_rfq_usd=25.0,
        max_bankroll_pct_per_rfq=0.05,
        max_bankroll_pct_per_game=0.01,
    )
    tracker = GameExposureTracker()

    legs_g1_a = [
        LegQuote("KXNCAAFSPREAD-26DEC18INDBYU-IND7", "KXNCAAFSPREAD-26DEC18INDBYU", "Sports", "yes", 0.50, 0.52, 500.0),
        LegQuote("KXFED-26DEC-T425", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 500.0),
    ]
    legs_g1_b = [
        LegQuote("KXNCAAFTOTAL-26DEC18INDBYU-O54", "KXNCAAFTOTAL-26DEC18INDBYU", "Sports", "yes", 0.50, 0.52, 500.0),
        LegQuote("KXHIGHNY-26DEC18-B50.5", "KXHIGHNY-26DEC18", "Climate and Weather", "yes", 0.70, 0.72, 500.0),
    ]
    legs_g2 = [
        LegQuote("KXNCAAFSPREAD-26DEC18CINALA-ALA6", "KXNCAAFSPREAD-26DEC18CINALA", "Sports", "yes", 0.50, 0.52, 500.0),
        LegQuote("KXFED-26DEC-T425", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 500.0),
    ]

    req1 = RfqRequest("rfq-g1-1", legs_g1_a, allowed_leg_misses=0, contracts=5, market_ticker="MVE-G1-1")
    d1 = generate_rfq_quote(req1, cfg, game_exposure=tracker.snapshot())
    assert d1.should_quote is True
    expected_loss_1 = rfq_quote_max_loss_usd(
        d1.yes_bid,
        d1.no_bid,
        d1.contracts,
        fee_type=req1.fee_type,
        fee_multiplier=req1.fee_multiplier,
    )
    assert d1.max_loss_usd == pytest.approx(expected_loss_1)
    assert expected_loss_1 > 2.5
    assert expected_loss_1 < 5.0
    tracker.record_open(
        "rfq-g1-1",
        "MVE-G1-1",
        ("26DEC18INDBYU",),
        d1.max_loss_usd,
        1000.0,
        game_leg_tickers=(("26DEC18INDBYU", "KXNCAAFSPREAD-26DEC18INDBYU-IND7"),),
    )

    req2 = RfqRequest("rfq-g1-2", legs_g1_b, allowed_leg_misses=0, contracts=5, market_ticker="MVE-G1-2")
    d2_capped = generate_rfq_quote(req2, cfg, game_exposure=tracker.snapshot())
    assert d2_capped.should_quote is False
    assert "game_exposure_cap" in d2_capped.rejection_reasons

    req_other = RfqRequest("rfq-g2-1", legs_g2, allowed_leg_misses=0, contracts=5, market_ticker="MVE-G2-1")
    d_other = generate_rfq_quote(req_other, cfg, game_exposure=tracker.snapshot())
    assert d_other.should_quote is True

    assert tracker.release_unfilled("rfq-g1-1") is True
    assert tracker.exposure_for("26DEC18INDBYU") == 0.0
    d2_after_unfilled = generate_rfq_quote(req2, cfg, game_exposure=tracker.snapshot())
    assert d2_after_unfilled.should_quote is True

    tracker.record_open(
        "rfq-g1-2",
        "MVE-G1-2",
        ("26DEC18INDBYU",),
        d2_after_unfilled.max_loss_usd,
        1010.0,
        game_leg_tickers=(("26DEC18INDBYU", "KXNCAAFTOTAL-26DEC18INDBYU-O54"),),
    )
    assert tracker.mark_held("rfq-g1-2") is True
    assert tracker.release_unfilled("rfq-g1-2") is False
    assert generate_rfq_quote(req1, cfg, game_exposure=tracker.snapshot()).should_quote is False

    assert tracker.release_settled_markets({"KXNCAAFTOTAL-26DEC18INDBYU-O54"}) == 1
    assert tracker.exposure_for("26DEC18INDBYU") == 0.0
    assert generate_rfq_quote(req1, cfg, game_exposure=tracker.snapshot()).should_quote is True


def test_rfq_kalshi_rules_dual_bid_075_cap_and_positive_ev_after_fees() -> None:
    ok, reasons = validate_rfq_quote(0.76, 0.76)
    assert ok is False
    assert "sum_ge_one" in reasons
    assert "dual_bid_exceeds_cap" in reasons

    ok_custom, reasons_custom = validate_rfq_quote(0.46, 0.46, max_dual_bid_price=0.45)
    assert ok_custom is False
    assert "dual_bid_exceeds_cap" in reasons_custom
    assert "sum_ge_one" not in reasons_custom

    ok_tick, reasons_tick = validate_rfq_quote(0.335, 0.20)
    assert ok_tick is False
    assert "invalid_tick_increment" in reasons_tick

    ok_sum, reasons_sum = validate_rfq_quote(0.55, 0.45)
    assert ok_sum is False
    assert "sum_ge_one" in reasons_sum

    ok_valid, reasons_valid = validate_rfq_quote(0.76, 0.20)
    assert ok_valid is True
    assert reasons_valid == ()

    req = RfqRequest(
        rfq_id="rfq-1",
        legs=_independent_legs(),
        allowed_leg_misses=1,
        contracts=10,
        fee_type="quadratic_with_combo_maker_fees",
    )
    cfg = RfqPricerConfig(bankroll_usd=500.0, edge_margin=0.015, correlation_haircut=0.02)
    decision = generate_rfq_quote(req, cfg)
    assert decision.should_quote is True
    assert decision.bounds is not None
    assert decision.yes_bid + decision.no_bid < 1.0
    assert not (decision.yes_bid > 0.75 and decision.no_bid > 0.75)

    valid_out, _ = validate_rfq_quote(decision.yes_bid, decision.no_bid)
    assert valid_out is True
    if decision.yes_bid > 0.0:
        yes_fee = fee_per_contract(decision.yes_bid, True, req.fee_type, req.fee_multiplier)
        assert decision.bounds.effective_low - decision.yes_bid - yes_fee >= cfg.edge_margin - 1e-9
        assert decision.ev_yes_conservative > 0.0
    if decision.no_bid > 0.0:
        no_fee = fee_per_contract(decision.no_bid, True, req.fee_type, req.fee_multiplier)
        assert (1.0 - decision.bounds.effective_high) - decision.no_bid - no_fee >= cfg.edge_margin - 1e-9
        assert decision.ev_no_conservative > 0.0


def test_rfq_no_side_parity_and_500_bankroll_notional_cap() -> None:
    leg_no = LegQuote("M1", "E1", "Cat1", "no", yes_bid=0.30, yes_ask=0.34, depth=200.0)
    assert math.isclose(leg_no.leg_bid, 0.66, abs_tol=1e-12)
    assert math.isclose(leg_no.leg_ask, 0.70, abs_tol=1e-12)
    assert math.isclose(leg_no.leg_mid, 0.68, abs_tol=1e-12)

    bounds = compute_fair_value_bounds(_independent_legs(), allowed_leg_misses=0, correlation_haircut=0.01)
    assert bounds.effective_low <= bounds.p_low <= bounds.p_mid <= bounds.p_high <= bounds.effective_high

    cfg = RfqPricerConfig(
        bankroll_usd=500.0,
        kelly_fraction=0.25,
        max_notional_per_rfq_usd=20.0,
        max_bankroll_pct_per_rfq=0.05,
    )
    small_req = RfqRequest("rfq-small", _independent_legs(), allowed_leg_misses=0, contracts=5)
    huge_req = RfqRequest("rfq-huge", _independent_legs(), allowed_leg_misses=0, contracts=500)
    d_small = generate_rfq_quote(small_req, cfg)
    d_huge = generate_rfq_quote(huge_req, cfg)
    assert d_small.should_quote is True
    assert d_small.kelly_notional_yes <= 20.0 + 1e-9
    assert d_small.kelly_notional_no <= 20.0 + 1e-9
    assert d_huge.should_quote is False
    assert "exceeds_risk_or_kelly_cap" in d_huge.rejection_reasons


def test_rfq_shadow_tracker_replay_lifecycle() -> None:
    books = {leg.market_ticker: leg for leg in _independent_legs()}
    tracker = RfqShadowTracker(RfqPricerConfig(bankroll_usd=500.0, max_notional_per_rfq_usd=25.0))

    ev1 = RfqCreatedEvent(
        rfq_id="rfq-win",
        leg_tickers=(
            ("KXHIGHNY-26DEC04-B58.5", "yes"),
            ("KXBTCD-26DEC0417-T50000", "yes"),
            ("KXFED-26DEC-T425", "yes"),
        ),
        allowed_leg_misses=0,
        contracts=5,
        ts=1000.0,
    )
    d1 = tracker.on_rfq_created(ev1, books)
    assert d1.should_quote is True and d1.yes_bid > 0.0

    assert tracker.on_rfq_accepted(RfqAcceptedEvent("rfq-win", "yes", d1.yes_bid + 0.05, 5, ts=1001.0)) is False
    assert tracker.on_rfq_accepted(RfqAcceptedEvent("rfq-win", "yes", d1.yes_bid, 5, ts=1002.0)) is True
    pnl_win = tracker.on_settlement(RfqSettlementEvent("rfq-win", combo_won=True, ts=2000.0))
    expected_fee = order_fee(d1.yes_bid, 5, True, "quadratic_with_combo_maker_fees", 1.0)
    assert math.isclose(pnl_win, 5.0 - 5.0 * d1.yes_bid - expected_fee, abs_tol=1e-9)

    ev2 = RfqCreatedEvent(
        rfq_id="rfq-del",
        leg_tickers=(
            ("KXHIGHNY-26DEC04-B58.5", "yes"),
            ("KXBTCD-26DEC0417-T50000", "yes"),
        ),
        allowed_leg_misses=0,
        contracts=5,
        ts=1010.0,
    )
    assert tracker.on_rfq_created(ev2, books).should_quote is True
    tracker.on_rfq_deleted(RfqDeletedEvent("rfq-del", reason="expired", ts=1025.0))

    ev3 = RfqCreatedEvent(
        rfq_id="rfq-missing",
        leg_tickers=(("UNKNOWN-MKT", "yes"), ("KXFED-26DEC-T425", "yes")),
        allowed_leg_misses=0,
        contracts=5,
        ts=1030.0,
    )
    assert tracker.on_rfq_created(ev3, books).should_quote is False

    summary = tracker.summary()
    assert summary.rfqs_seen == 3
    assert summary.rfqs_quoted == 2
    assert summary.rfqs_rejected == 1
    assert summary.rfqs_deleted == 1
    assert summary.fills_simulated == 1
    assert summary.settled_fills == 1
    assert summary.expected_ev_usd > 0.0
    assert math.isclose(summary.realized_pnl_usd, pnl_win, abs_tol=1e-9)
    assert summary.rejection_counts["missing_leg_orderbook"] == 1


def test_check_leg_book_emptied_and_rfq_pricer_depth_drop_guard() -> None:
    # 100% -> 5% with 3 earlier snapshots rejects
    emptied, median = check_leg_book_emptied(5.0, [100.0, 100.0, 100.0], min_ratio=0.25, min_samples=3)
    assert emptied is True
    assert median == pytest.approx(100.0)

    # 100% -> 60% passes
    emptied, median = check_leg_book_emptied(60.0, [100.0, 100.0, 100.0], min_ratio=0.25, min_samples=3)
    assert emptied is False
    assert median == pytest.approx(100.0)

    # Fewer than 3 earlier snapshots does not reject
    emptied, median = check_leg_book_emptied(5.0, [100.0, 100.0], min_ratio=0.25, min_samples=3)
    assert emptied is False
    assert median is None

    emptied, median = check_leg_book_emptied(0.0, [], min_ratio=0.25, min_samples=3)
    assert emptied is False
    assert median is None

    # Outlier-resistant median and configurable ratio
    emptied, median = check_leg_book_emptied(20.0, [100.0, 100.0, 100.0, 5000.0], min_ratio=0.25, min_samples=3)
    assert emptied is True
    assert median == pytest.approx(100.0)

    emptied, median = check_leg_book_emptied(40.0, [100.0, 100.0, 100.0], min_ratio=0.50, min_samples=3)
    assert emptied is True
    assert median == pytest.approx(100.0)

    # End-to-end generate_rfq_quote: depth 50 >= min_leg_depth (10), but 5% of 1000 median -> leg_book_emptied
    cfg = RfqPricerConfig(bankroll_usd=500.0, min_leg_depth=10.0, min_depth_drop_ratio=0.25)
    emptied_legs = [
        LegQuote(
            "KXNFLGAME-26DEC17SFLAC-SF",
            "KXNFLGAME-26DEC17SFLAC",
            "Sports",
            "yes",
            0.52,
            0.54,
            50.0,
            trailing_median_depth=1000.0,
        ),
        LegQuote("KXFED-26DEC-T425", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 300.0, trailing_median_depth=320.0),
    ]
    d_emptied = generate_rfq_quote(RfqRequest("rfq-emptied", emptied_legs, allowed_leg_misses=0, contracts=5), cfg)
    assert d_emptied.should_quote is False
    assert "leg_book_emptied" in d_emptied.rejection_reasons
    assert "insufficient_leg_depth" not in d_emptied.rejection_reasons

    # 60% of median passes
    healthy_legs = [
        LegQuote(
            "KXNFLGAME-26DEC17SFLAC-SF",
            "KXNFLGAME-26DEC17SFLAC",
            "Sports",
            "yes",
            0.52,
            0.54,
            600.0,
            trailing_median_depth=1000.0,
        ),
        LegQuote("KXFED-26DEC-T425", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 300.0, trailing_median_depth=320.0),
    ]
    d_healthy = generate_rfq_quote(RfqRequest("rfq-healthy", healthy_legs, allowed_leg_misses=0, contracts=5), cfg)
    assert d_healthy.should_quote is True
    assert d_healthy.rejection_reasons == ()

    # Missing trailing_median (<3 samples) does not reject
    warmup_legs = [
        LegQuote(
            "KXNFLGAME-26DEC17SFLAC-SF",
            "KXNFLGAME-26DEC17SFLAC",
            "Sports",
            "yes",
            0.52,
            0.54,
            50.0,
            trailing_median_depth=None,
        ),
        LegQuote("KXFED-26DEC-T425", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 300.0, trailing_median_depth=None),
    ]
    d_warmup = generate_rfq_quote(RfqRequest("rfq-warmup", warmup_legs, allowed_leg_misses=0, contracts=5), cfg)
    assert d_warmup.should_quote is True


def test_match_rfq_trades_win_loss_tie_no_trade_window_no_side_and_ambiguous() -> None:
    t0 = 1797398602.5
    del_ts = 1797398604.5

    win = match_rfq_trades(
        rfq_id="rfq-win",
        ts=t0,
        deleted_ts=del_ts,
        p_mid=0.0244,
        yes_bid=0.0,
        no_bid=0.93,
        trades=[
            {
                "created_time": "2026-12-16T05:23:22.004144Z",
                "count_fp": "10.00",
                "taker_outcome_side": "yes",
                "yes_price_dollars": "0.2550",
                "no_price_dollars": "0.7450",
            },
            {
                "created_time": "2026-12-16T05:23:24.000000Z",
                "count_fp": "30.00",
                "taker_outcome_side": "yes",
                "yes_price_dollars": "0.2150",
                "no_price_dollars": "0.7850",
            },
        ],
    )
    assert win.status == "traded"
    assert win.trade_count == 2
    assert win.contracts == pytest.approx(40.0)
    assert win.taker_outcome_side == "yes"
    assert win.maker_price == pytest.approx(0.775)
    assert win.our_bid == pytest.approx(0.93)
    assert win.would_win == RFQ_OUTCOME_WIN
    assert win.gap == pytest.approx(0.775 - 0.93)
    assert win.winner_margin == pytest.approx((1.0 - 0.0244) - 0.775)
    assert win.our_margin == pytest.approx((1.0 - 0.0244) - 0.93)

    loss = match_rfq_trades(
        rfq_id="rfq-loss",
        ts=t0,
        deleted_ts=del_ts,
        p_mid=0.30,
        yes_bid=0.25,
        no_bid=0.65,
        trades=[
            {
                "created_time": "2026-12-16T05:23:23.000000Z",
                "count_fp": "5.00",
                "taker_outcome_side": "yes",
                "yes_price_dollars": "0.3030",
                "no_price_dollars": "0.6970",
            }
        ],
    )
    assert loss.status == "traded"
    assert loss.would_win == RFQ_OUTCOME_LOSS
    assert loss.gap == pytest.approx(0.047)
    assert loss.winner_margin == pytest.approx(0.003)
    assert loss.our_margin == pytest.approx(0.05)

    tie = match_rfq_trades(
        rfq_id="rfq-tie",
        ts=t0,
        deleted_ts=del_ts,
        p_mid=0.30,
        yes_bid=0.25,
        no_bid=0.65,
        trades=[
            {
                "created_time": "2026-12-16T05:23:23.000000Z",
                "count_fp": "5.00",
                "taker_outcome_side": "yes",
                "yes_price_dollars": "0.3495",
                "no_price_dollars": "0.6505",
            }
        ],
    )
    assert tie.status == "traded"
    assert tie.would_win == RFQ_OUTCOME_TIE
    assert tie.would_win not in (RFQ_OUTCOME_WIN, RFQ_OUTCOME_LOSS)

    no_trade = match_rfq_trades(
        rfq_id="rfq-none",
        ts=t0,
        deleted_ts=del_ts,
        p_mid=0.30,
        yes_bid=0.25,
        no_bid=0.65,
        trades=[],
    )
    assert no_trade.status == "no_trade"
    assert no_trade.trade_count == 0
    assert no_trade.would_win is None

    outside = match_rfq_trades(
        rfq_id="rfq-outside",
        ts=t0,
        deleted_ts=del_ts,
        p_mid=0.30,
        yes_bid=0.25,
        no_bid=0.65,
        trades=[
            {
                "created_time": "2026-12-16T05:23:19.000000Z",
                "count_fp": "5.00",
                "taker_outcome_side": "yes",
                "yes_price_dollars": "0.3500",
                "no_price_dollars": "0.6500",
            },
            {
                "created_time": "2026-12-16T05:23:28.500000Z",
                "count_fp": "5.00",
                "taker_outcome_side": "yes",
                "yes_price_dollars": "0.3500",
                "no_price_dollars": "0.6500",
            },
        ],
    )
    assert outside.status == "no_trade"
    assert outside.trade_count == 0

    buyer_no = match_rfq_trades(
        rfq_id="rfq-buy-no",
        ts=t0,
        deleted_ts=None,
        p_mid=0.40,
        yes_bid=0.35,
        no_bid=0.55,
        trades=[
            {
                "created_time": "2026-12-16T05:24:22.000000Z",
                "count_fp": "12.00",
                "taker_outcome_side": "no",
                "yes_price_dollars": "0.3200",
                "no_price_dollars": "0.6800",
            }
        ],
    )
    assert buyer_no.status == "traded"
    assert buyer_no.taker_outcome_side == "no"
    assert buyer_no.maker_price == pytest.approx(0.32)
    assert buyer_no.our_bid == pytest.approx(0.35)
    assert buyer_no.would_win == RFQ_OUTCOME_WIN
    assert buyer_no.gap == pytest.approx(-0.03)
    assert buyer_no.winner_margin == pytest.approx(0.08)
    assert buyer_no.our_margin == pytest.approx(0.05)

    amb = match_rfq_trades(
        rfq_id="rfq-amb",
        ts=t0,
        deleted_ts=del_ts,
        p_mid=0.30,
        yes_bid=0.25,
        no_bid=0.65,
        trades=[
            {
                "created_time": "2026-12-16T05:23:23.000000Z",
                "count_fp": "5.00",
                "taker_outcome_side": "yes",
                "yes_price_dollars": "0.3500",
                "no_price_dollars": "0.6500",
            }
        ],
        ambiguous=True,
    )
    assert amb.status == "ambiguous"
    assert amb.would_win is None


def test_tick_buffer_5hz_subsampling_and_realized_vol() -> None:
    buf = TickBuffer(index_id="BRTI", window_sec=300.0)
    sigma_target = 0.60
    step_log_ret = sigma_target / math.sqrt(YEAR_SEC)
    price = 50_000.0
    ts = 1_700_000_000.0
    for sec in range(121):
        for sub in range(5):
            t = ts + sec + sub * 0.2
            buf.push(t, price)
        sign = 1.0 if sec % 2 == 0 else -1.0
        price *= math.exp(sign * step_log_ret)

    rvol = buf.realized_vol_annualized(lookback_sec=120.0, sample_interval_sec=1.0)
    assert rvol is not None
    assert math.isclose(rvol, sigma_target, rel_tol=0.05)

    buf.push(ts + 1000.0, price)
    assert len(buf.samples_in_window(ts, ts + 200.0)) == 0

    closes = [100.0 * math.exp((1 if i % 2 == 0 else -1) * 0.001) for i in range(61)]
    cvol = realized_vol_from_closes(closes, interval_sec=60.0)
    assert cvol is not None and cvol > 0.0


def test_digital_call_lognormal_student_t_tails_and_delta() -> None:
    spot = 50_000.0
    tau = 3600.0
    sigma = 0.65

    p_atm = digital_call_prob(spot, spot, tau, sigma)
    assert 0.49 < p_atm < 0.505

    p_low_k = digital_call_prob(spot, 49_500.0, tau, sigma)
    p_mid_k = digital_call_prob(spot, 50_000.0, tau, sigma)
    p_high_k = digital_call_prob(spot, 50_500.0, tau, sigma)
    assert p_low_k > p_mid_k > p_high_k

    p_between = digital_range_prob(spot, 49_500.0, 50_500.0, "between", tau, sigma)
    assert math.isclose(p_between, p_low_k - p_high_k, abs_tol=1e-12)

    otm_strike = 51_000.0
    p_gauss = digital_call_prob(spot, otm_strike, tau, sigma, df=None)
    p_fat = digital_call_prob(spot, otm_strike, tau, sigma, df=5.0)
    p_near_gauss = digital_call_prob(spot, otm_strike, tau, sigma, df=1000.0)
    assert p_fat > p_gauss
    assert math.isclose(p_near_gauss, p_gauss, rel_tol=0.05)

    for df_val in (None, 6.0):
        k = 50_250.0
        eps = 1.0
        num_delta = (
            digital_call_prob(spot + eps, k, tau, sigma, df=df_val)
            - digital_call_prob(spot - eps, k, tau, sigma, df=df_val)
        ) / (2.0 * eps)
        ana_delta = digital_delta(spot, k, tau, sigma, df=df_val)
        assert math.isclose(ana_delta, num_delta, rel_tol=1e-4)
        cancel_usd = delta_cancel_threshold_usd(ana_delta, max_fair_move=0.01)
        assert math.isclose(cancel_usd * ana_delta, 0.01, rel_tol=1e-9)


def test_twap_exact_brownian_bridge_variance_at_m1_m30_m60() -> None:
    spot = 50_000.0
    sigma = 0.70
    v1 = (spot * sigma) ** 2 / YEAR_SEC

    for m in (1, 30, 60):
        brute_cov_sum = sum(min(i, j) for i in range(1, m + 1) for j in range(1, m + 1))
        expected_var_rem = v1 * brute_cov_sum / (m * m)
        actual_var_rem = twap_remaining_average_variance(spot, sigma, m, sample_dt_sec=1.0)
        assert math.isclose(actual_var_rem, expected_var_rem, rel_tol=1e-12)

        expected_full = ((m / 60.0) ** 2) * expected_var_rem
        actual_full = twap_full_average_variance(spot, sigma, observed_samples=60 - m, total_samples=60)
        assert math.isclose(actual_full, expected_full, rel_tol=1e-12)

    assert math.isclose(twap_remaining_average_variance(spot, sigma, 1), v1, rel_tol=1e-12)
    assert math.isclose(twap_remaining_average_variance(spot, sigma, 30), v1 * (31 * 61) / 180.0, rel_tol=1e-12)
    assert math.isclose(twap_remaining_average_variance(spot, sigma, 60), v1 * (61 * 121) / 360.0, rel_tol=1e-12)

    vars_full = [twap_full_average_variance(spot, sigma, k, 60) for k in (0, 15, 30, 45, 59, 60)]
    assert all(a > b for a, b in zip(vars_full, vars_full[1:]))
    assert vars_full[-1] == 0.0


def test_twap_lock_in_certainty_and_collapse_as_k_approaches_60() -> None:
    strike = 50_000.0
    sigma = 0.65

    guaranteed_yes = price_twap_settlement(
        spot=49_000.0,
        strike=strike,
        sigma=sigma,
        sum_locked=55 * 60_000.0,
        observed_samples=55,
        total_samples=60,
    )
    assert guaranteed_yes.prob_yes == 1.0
    assert guaranteed_yes.locked_outcome == "yes"
    assert guaranteed_yes.delta == 0.0
    assert guaranteed_yes.delta_cancel_usd == math.inf

    guaranteed_no_less = price_twap_settlement(
        spot=49_000.0,
        strike=strike,
        sigma=sigma,
        sum_locked=55 * 60_000.0,
        observed_samples=55,
        total_samples=60,
        strike_type="less",
    )
    assert guaranteed_no_less.prob_yes == 0.0
    assert guaranteed_no_less.locked_outcome == "no"

    high_path = [
        price_twap_settlement(
            spot=50_001.0,
            strike=strike,
            sigma=sigma,
            sum_locked=k * 50_001.0,
            observed_samples=k,
            total_samples=60,
        ).prob_yes
        for k in (10, 30, 50, 58, 60)
    ]
    assert high_path[0] < high_path[1] < high_path[2] < high_path[3] < high_path[4]
    assert high_path[3] > 0.99
    assert high_path[-1] == 1.0

    low_path = [
        price_twap_settlement(
            spot=49_999.0,
            strike=strike,
            sigma=sigma,
            sum_locked=k * 49_999.0,
            observed_samples=k,
            total_samples=60,
        ).prob_yes
        for k in (10, 30, 50, 58, 60)
    ]
    assert low_path[0] > low_path[1] > low_path[2] > low_path[3] > low_path[4]
    assert low_path[3] < 0.01
    assert low_path[-1] == 0.0


def test_crypto_implied_vol_inversion_and_strike_consistency() -> None:
    spot = 50_000.0
    tau = 7200.0
    true_sigma = 0.72
    strike = 50_600.0
    for df_val in (None, 6.0):
        fair = digital_call_prob(spot, strike, tau, true_sigma, df=df_val)
        fitted = implied_vol_digital(fair, spot, strike, tau, df=df_val)
        assert fitted is not None
        assert math.isclose(fitted, true_sigma, abs_tol=1e-4)

    quotes_arb = [
        CryptoMarketQuote("KXBTCD-T49000", "KXBTCD-EV", "KXBTCD", "greater", 49_000.0, None, 0.70, 0.72, 100.0, 100.0, 2000.0),
        CryptoMarketQuote("KXBTCD-T50000", "KXBTCD-EV", "KXBTCD", "greater", 50_000.0, None, 0.75, 0.77, 100.0, 100.0, 2000.0),
        CryptoMarketQuote("KXBTCD-T51000", "KXBTCD-EV", "KXBTCD", "greater", 51_000.0, None, 0.30, 0.32, 100.0, 100.0, 2000.0),
    ]
    anomalies = check_strike_consistency(quotes_arb)
    kinds = {a.kind for a in anomalies}
    assert "monotonicity_arb" in kinds
    assert "butterfly_kink" in kinds

    dutch_range = [
        CryptoMarketQuote("KXBTC-L", "KXBTC-EV", "KXBTC", "less", None, 49_500.0, 0.35, 0.38, 100.0, 100.0, 2000.0),
        CryptoMarketQuote("KXBTC-B", "KXBTC-EV", "KXBTC", "between", 49_500.0, 50_500.0, 0.40, 0.43, 100.0, 100.0, 2000.0),
        CryptoMarketQuote("KXBTC-G", "KXBTC-EV", "KXBTC", "greater", 50_500.0, None, 0.30, 0.33, 100.0, 100.0, 2000.0),
    ]
    range_anoms = check_strike_consistency(dutch_range)
    assert any(a.kind == "partition_bid_sum" for a in range_anoms)


def test_weather_station_resolution_metar_remarks_and_lst_window() -> None:
    assert resolve_station("KXHIGHNY").icao == "KNYC"
    assert resolve_station("KXHIGHCHI").icao == "KMDW"
    assert resolve_station("KXHIGHMIA").icao == "KMIA"
    assert resolve_station("KXHIGHAUS").icao == "KAUS"
    assert resolve_station("KXHIGHLAX").icao == "KLAX"
    assert resolve_station("KXHIGHDEN").icao == "KDEN"
    assert resolve_station("KXHIGHPHIL").icao == "KPHL"
    assert resolve_station("KXHIGHPHI").icao == "KPHL"
    assert resolve_station("KXHIGHTHOU").icao == "KHOU"
    assert resolve_station("KXLOWTCHI").icao == "KMDW"
    assert resolve_station("KXHIGHNEW", "recorded at Boston (CLIBOS) for Dec 4").icao == "KBOS"
    assert parse_event_date("KXHIGHNY-26DEC04") == dt.date(2026, 12, 4)

    rmk = parse_metar_remarks(
        "METAR KNYC 040551Z AUTO VRB05KT 10SM CLR 11/05 A3022 RMK AO2 SLP224 T01110050 10128 20106 P0025 401390067 $"
    )
    assert math.isclose(rmk.precise_temp_f, celsius_to_fahrenheit(11.1), abs_tol=1e-9)
    assert math.isclose(rmk.six_hour_max_f, celsius_to_fahrenheit(12.8), abs_tol=1e-9)
    assert math.isclose(rmk.six_hour_min_f, celsius_to_fahrenheit(10.6), abs_tol=1e-9)
    assert math.isclose(rmk.twenty_four_hour_max_f, celsius_to_fahrenheit(13.9), abs_tol=1e-9)
    assert math.isclose(rmk.twenty_four_hour_min_f, celsius_to_fahrenheit(6.7), abs_tol=1e-9)
    assert math.isclose(rmk.hourly_precip_in, 0.25, abs_tol=1e-9)

    rmk_neg = parse_metar_remarks("METAR KDEN 040653Z RMK AO2 T10221056")
    assert math.isclose(rmk_neg.precise_temp_f, celsius_to_fahrenheit(-2.2), abs_tol=1e-9)

    target_date = dt.date(2026, 12, 4)
    start_ts, end_ts = climate_day_window_utc(target_date, -5)
    obs = [
        MetarObservation("KNYC", start_ts - 3600.0, 65.0),
        MetarObservation("KNYC", start_ts + 3600.0, 51.0, six_hour_max_f=64.0),
        MetarObservation("KNYC", start_ts + 13 * 3600.0, 57.0, six_hour_max_f=59.0),
    ]
    summary = summarize_climate_day(obs, target_date, -5)
    assert summary.obs_count == 2
    assert math.isclose(summary.observed_max_f, 59.0, abs_tol=1e-9)
    assert math.isclose(summary.observed_min_f, 51.0, abs_tol=1e-9)


def test_weather_hard_bound_detection_high_low_and_rain() -> None:
    b_less_73 = WeatherBracket("KXHIGH-T74", "EV", "KXHIGHNY", "high", "less", None, 74.0, 0.05, 0.06)
    b_mid_72_73 = WeatherBracket("KXHIGH-B72.5", "EV", "KXHIGHNY", "high", "between", 72.0, 73.0, 0.10, 0.12)
    b_mid_74_75 = WeatherBracket("KXHIGH-B74.5", "EV", "KXHIGHNY", "high", "between", 74.0, 75.0, 0.40, 0.42)
    b_gt_74 = WeatherBracket("KXHIGH-G73", "EV", "KXHIGHNY", "high", "greater", 73.0, None, 0.90, 0.92)

    assert evaluate_hard_bound(b_less_73, observed_max_f=74.0).state == "dead"
    assert evaluate_hard_bound(b_less_73, observed_max_f=74.0).guaranteed_prob == 0.0
    assert evaluate_hard_bound(b_mid_72_73, observed_max_f=74.0).state == "dead"
    assert evaluate_hard_bound(b_mid_74_75, observed_max_f=74.0).state == "open"
    assert evaluate_hard_bound(b_gt_74, observed_max_f=74.0).state == "locked"
    assert evaluate_hard_bound(b_gt_74, observed_max_f=74.0).guaranteed_prob == 1.0

    assert evaluate_hard_bound(b_less_73, observed_max_f=73.8, cli_rounding_buffer_f=0.5).state == "open"

    b_low_lock = WeatherBracket("KXLOW-T33", "EV", "KXLOWTNYC", "low", "less", None, 33.0, 0.88, 0.90)
    b_low_dead = WeatherBracket("KXLOW-G32", "EV", "KXLOWTNYC", "low", "greater", 32.0, None, 0.04, 0.05)
    assert evaluate_hard_bound(b_low_lock, observed_min_f=32.0).state == "locked"
    assert evaluate_hard_bound(b_low_dead, observed_min_f=32.0).state == "dead"

    b_rain = WeatherBracket("KXRAIN-2", "EV", "KXRAINNYCM", "rain", "greater", 2.0, None, 0.90, 0.95)
    assert evaluate_hard_bound(b_rain, observed_precip_in=2.15).state == "locked"
    assert evaluate_hard_bound(b_rain, observed_precip_in=1.80).state == "open"


def test_weather_event_partition_sums_to_one_and_flags_stale_and_favorites() -> None:
    station = STATIONS_BY_ICAO["KNYC"]
    target_date = dt.date(2026, 12, 4)
    start_ts, _ = climate_day_window_utc(target_date, station.lst_utc_offset_hours)
    brackets = [
        WeatherBracket("KXHIGHNY-26DEC04-T56", "KXHIGHNY-26DEC04", "KXHIGHNY", "high", "less", None, 56.0, 0.04, 0.06),
        WeatherBracket("KXHIGHNY-26DEC04-B56.5", "KXHIGHNY-26DEC04", "KXHIGHNY", "high", "between", 56.0, 57.0, 0.12, 0.14),
        WeatherBracket("KXHIGHNY-26DEC04-B58.5", "KXHIGHNY-26DEC04", "KXHIGHNY", "high", "between", 58.0, 59.0, 0.48, 0.50),
        WeatherBracket("KXHIGHNY-26DEC04-B60.5", "KXHIGHNY-26DEC04", "KXHIGHNY", "high", "between", 60.0, 61.0, 0.25, 0.27),
        WeatherBracket("KXHIGHNY-26DEC04-B62.5", "KXHIGHNY-26DEC04", "KXHIGHNY", "high", "between", 62.0, 63.0, 0.05, 0.07),
        WeatherBracket("KXHIGHNY-26DEC04-T63", "KXHIGHNY-26DEC04", "KXHIGHNY", "high", "greater", 63.0, None, 0.01, 0.02),
    ]

    morning_probs = [
        bracket_fair_probability(
            b,
            observed_max_f=52.0,
            forecast_remaining_temps_f=[55.0, 58.0, 59.0, 57.0],
            remaining_hours=18.0,
        )[0]
        for b in brackets
    ]
    assert math.isclose(sum(morning_probs), 1.0, abs_tol=1e-9)

    afternoon_probs = [
        bracket_fair_probability(
            b,
            observed_max_f=59.6,
            forecast_remaining_temps_f=[54.0, 52.0, 50.0],
            remaining_hours=5.0,
        )[0]
        for b in brackets
    ]
    assert math.isclose(sum(afternoon_probs), 1.0, abs_tol=1e-9)
    assert afternoon_probs[3] > afternoon_probs[2]

    summary = DailyObservationSummary(
        icao="KNYC",
        target_date=target_date,
        observed_max_f=60.0,
        observed_min_f=48.0,
        latest_temp_f=53.0,
        latest_obs_ts=start_ts + 19 * 3600.0,
        obs_count=19,
        has_24h_summary=False,
        total_precip_in=0.0,
    )
    forecast = [(start_ts + h * 3600.0, 53.0 - 0.5 * (h - 19)) for h in range(19, 24)]
    report = evaluate_weather_event(
        brackets,
        station,
        target_date,
        summary,
        now_ts=start_ts + 19 * 3600.0,
        forecast_hourly=forecast,
    )
    assert math.isclose(sum(s.fair_prob for s in report.signals), 1.0, abs_tol=1e-9)

    sig_by_ticker = {s.ticker: s for s in report.signals}
    assert sig_by_ticker["KXHIGHNY-26DEC04-T56"].hard_bound_state == "dead"
    assert sig_by_ticker["KXHIGHNY-26DEC04-T56"].is_stale_quote is True
    assert sig_by_ticker["KXHIGHNY-26DEC04-B58.5"].hard_bound_state == "dead"
    assert sig_by_ticker["KXHIGHNY-26DEC04-B58.5"].is_stale_quote is True

    winner = sig_by_ticker["KXHIGHNY-26DEC04-B60.5"]
    assert winner.fair_prob > 0.90
    assert winner.favorite_side == "yes"
    assert winner.favorite_maker_bid is not None and winner.favorite_maker_bid >= 0.85
    assert winner.favorite_ev_per_contract > 0.0


def test_weather_rejects_isolated_asos_speci_spike_and_unconfirmed_24h_max() -> None:
    target_date = dt.date(2026, 12, 15)
    start_ts, end_ts = climate_day_window_utc(target_date, -5)
    obs = [
        MetarObservation("KMIA", start_ts + 6 * 3600 + 53 * 60, 78.98, six_hour_max_f=78.98, raw_ob="METAR KMIA T02610233 10261"),
        MetarObservation("KMIA", start_ts + 10 * 3600 + 53 * 60, 73.04, raw_ob="METAR KMIA T02280194"),
        MetarObservation(
            "KMIA",
            start_ts + 11 * 3600 + 49 * 60,
            82.40,
            raw_ob="SPECI KMIA 151649Z 28/18 RMK AO2 $",
            has_precise_temp=False,
            has_maintenance_flag=True,
        ),
        MetarObservation(
            "KMIA",
            start_ts + 11 * 3600 + 53 * 60,
            73.94,
            raw_ob="METAR KMIA 151653Z COR 23/18 RMK AO2 T02330183 $",
            has_precise_temp=True,
            has_maintenance_flag=True,
        ),
        MetarObservation(
            "KMIA",
            end_ts - 7 * 60,
            68.00,
            twenty_four_hour_max_f=82.94,
            twenty_four_hour_min_f=68.00,
            raw_ob="METAR KMIA 160453Z 20/20 RMK AO2 T02000194 402830200 PNO $",
            has_precise_temp=True,
            has_maintenance_flag=True,
        ),
    ]
    summary = summarize_climate_day(obs, target_date, -5)
    assert summary.observed_max_f == pytest.approx(78.98, abs=1e-6)
    assert summary.has_sensor_anomaly is True
    assert summary.has_24h_summary is False

    clean_obs = [
        MetarObservation("KMIA", start_ts + 12 * 3600, 78.0, raw_ob="METAR KMIA T02560200"),
        MetarObservation("KMIA", start_ts + 13 * 3600, 79.0, raw_ob="METAR KMIA T02610200"),
        MetarObservation("KMIA", end_ts - 7 * 60, 72.0, twenty_four_hour_max_f=80.8, raw_ob="METAR KMIA T02220200 402710222"),
    ]
    clean_summary = summarize_climate_day(clean_obs, target_date, -5)
    assert clean_summary.observed_max_f == pytest.approx(80.8, abs=1e-6)
    assert clean_summary.has_sensor_anomaly is False
    assert clean_summary.has_24h_summary is True


def test_fetch_metar_observations_chunks_and_splits_on_api_row_cap() -> None:
    import httpx
    from pmbot.engines.weather_anchor import fetch_metar_observations

    seen_chunks: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ids = request.url.params["ids"].split(",")
        seen_chunks.append(ids)
        if len(ids) > 1 and "KNYC" in ids:
            rows = [
                {"icaoId": ids[0], "obsTime": 1_797_300_000 + i * 60, "temp": 20.0, "rawOb": f"METAR {ids[0]} T02000100"}
                for i in range(400)
            ]
            return httpx.Response(200, json=rows)
        rows = [
            {"icaoId": icao, "obsTime": 1_797_300_000, "temp": 21.0, "rawOb": f"METAR {icao} T02100100"}
            for icao in ids
        ]
        return httpx.Response(200, json=rows)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = fetch_metar_observations(["KATL", "KBOS", "KDEN", "KLAX", "KMIA", "KNYC"], hours=48, http=http)

    assert all(len(c) <= 3 for c in seen_chunks)
    assert ["KNYC"] in seen_chunks
    assert set(res.keys()) == {"KATL", "KBOS", "KDEN", "KLAX", "KMIA", "KNYC"}
    assert all(len(v) == 1 for v in res.values())


def test_metar_nws_fallback_and_realtime_merge() -> None:
    import httpx
    from pmbot.engines.weather_anchor import fetch_metar_observations, merge_realtime_observations

    def handler(request: httpx.Request) -> httpx.Response:
        if "aviationweather.gov" in str(request.url):
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "properties": {
                            "timestamp": "2026-12-17T00:55:00+00:00",
                            "temperature": {"value": 22.0},
                            "rawMessage": "",
                        }
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = fetch_metar_observations(["KMIA"], hours=48, http=http)
    assert len(res["KMIA"]) == 1
    assert res["KMIA"][0].temp_f == pytest.approx(71.6, abs=1e-6)

    base = [MetarObservation("KMIA", 1_797_465_000.0, 68.0)]
    rt = [
        MetarObservation("KMIA", 1_797_465_060.0, 68.0),
        MetarObservation("KMIA", 1_797_468_900.0, 71.6),
    ]
    merged = merge_realtime_observations(base, rt)
    assert len(merged) == 2
    assert merged[-1].temp_f == pytest.approx(71.6, abs=1e-6)


@pytest.mark.parametrize("game", ["26DEC19M05KOE", "26DEC19T1GEN", "26DEC191930M05KOE"])
def test_two_bets_on_one_match_are_refused_when_a_team_code_has_a_digit(game):
    legs = [
        LegQuote(f"KXBUNDESLIGA{kind}-{game}-X", f"KXBUNDESLIGA{kind}-{game}", "Sports", "yes", 0.50, 0.52, 500.0)
        for kind in ("GAME", "TOTAL")
    ]
    assert check_independence(legs, 0).reasons == ("same_game_correlation",)


def test_dates_and_crypto_hours_are_not_taken_for_games():
    for event in ("KXHIGHNY-26DEC19", "KXBTCD-26DEC1917", "KXBTC15M-26DEC191730", "KXFED-26DEC"):
        assert extract_game_key(event) is None
