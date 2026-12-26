from __future__ import annotations

import pytest

from pmbot.engines.weather_anchor import parse_metar_remarks

REPORT = "KMDW 142353Z 10022G45KT 10SM OVC020 M04/M09 A2990 RMK AO2 {wind}SLP142 T10441094 {groups}"


@pytest.mark.parametrize("wind", ["", "PK WND 10045/1833 ", "PK WND 11038/33 ", "PK WND 20145/1833 ", "PK WND 21029/07 "])
@pytest.mark.parametrize("groups, high, low", [("11033 21056 58012", -3.3, -5.6), ("58012", None, None), ("11033 21056=", -3.3, -5.6)])
def test_a_peak_gust_is_never_read_as_a_six_hour_temperature(wind, groups, high, low):
    remarks = parse_metar_remarks(REPORT.format(wind=wind, groups=groups))
    to_f = lambda c: None if c is None else pytest.approx(c * 9 / 5 + 32)
    assert remarks.six_hour_max_f == to_f(high)
    assert remarks.six_hour_min_f == to_f(low)
