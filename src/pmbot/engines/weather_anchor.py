from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass
from typing import Literal, Sequence

import httpx

from ..kalshi.client import KalshiClient, dollars
from ..kalshi.fees import fee_per_contract
from ..lp import Program, load_programs
from .crypto_pricer import norm_cdf

WeatherMetric = Literal["high", "low", "rain"]

_CLI_CODE_RE = re.compile(r"\(CLI([A-Z]{3})\)")
_EVENT_DATE_RE = re.compile(r"-(\d{2})([A-Z]{3})(\d{2})(?:-|$)")
_TEMP_RMK_RE = re.compile(r"\bT([01])(\d{3})(?:[01]\d{3})?\b")
_SIX_HR_MAX_RE = re.compile(r"(?<![\w/])1([01])(\d{3})(?![\w/])")
_SIX_HR_MIN_RE = re.compile(r"(?<![\w/])2([01])(\d{3})(?![\w/])")
_TWENTY_FOUR_HR_RE = re.compile(r"\b4([01])(\d{3})([01])(\d{3})\b")
_PRECIP_HR_RE = re.compile(r"\bP(\d{4})\b")
_MAINT_FLAG_RE = re.compile(r"(?:^|\s)\$(?:\s|$)")

_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

NWS_HEADERS = {
    "User-Agent": "pmbot/0.1 (public-weather-research)",
    "Accept": "application/geo+json",
}


@dataclass(frozen=True, slots=True)
class StationSpec:
    icao: str
    cli_id: str
    city: str
    lst_utc_offset_hours: int
    lat: float
    lon: float


STATIONS_BY_ICAO: dict[str, StationSpec] = {
    "KNYC": StationSpec("KNYC", "NYC", "New York City", -5, 40.7790, -73.9692),
    "KMDW": StationSpec("KMDW", "MDW", "Chicago Midway", -6, 41.7841, -87.7552),
    "KMIA": StationSpec("KMIA", "MIA", "Miami", -5, 25.7881, -80.3169),
    "KAUS": StationSpec("KAUS", "AUS", "Austin", -6, 30.1831, -97.6806),
    "KLAX": StationSpec("KLAX", "LAX", "Los Angeles", -8, 33.9382, -118.3866),
    "KDEN": StationSpec("KDEN", "DEN", "Denver", -7, 39.8466, -104.6562),
    "KPHL": StationSpec("KPHL", "PHL", "Philadelphia", -5, 39.8733, -75.2268),
    "KATL": StationSpec("KATL", "ATL", "Atlanta", -5, 33.6297, -84.4422),
    "KBOS": StationSpec("KBOS", "BOS", "Boston", -5, 42.3606, -71.0097),
    "KDFW": StationSpec("KDFW", "DFW", "Dallas-Fort Worth", -6, 32.8974, -97.0220),
    "KDCA": StationSpec("KDCA", "DCA", "Washington DC", -5, 38.8472, -77.0345),
    "KEWR": StationSpec("KEWR", "EWR", "Newark", -5, 40.6828, -74.1692),
    "KHOU": StationSpec("KHOU", "HOU", "Houston Hobby", -6, 29.6458, -95.2821),
    "KLAS": StationSpec("KLAS", "LAS", "Las Vegas", -8, 36.0719, -115.1634),
    "KMSP": StationSpec("KMSP", "MSP", "Minneapolis", -6, 44.8852, -93.2313),
    "KMSY": StationSpec("KMSY", "MSY", "New Orleans", -6, 29.9974, -90.2777),
    "KOKC": StationSpec("KOKC", "OKC", "Oklahoma City", -6, 35.3843, -97.6003),
    "KPHX": StationSpec("KPHX", "PHX", "Phoenix", -7, 33.4278, -112.0037),
    "KSAN": StationSpec("KSAN", "SAN", "San Diego", -8, 32.7364, -117.1973),
    "KSAT": StationSpec("KSAT", "SAT", "San Antonio", -6, 29.5443, -98.4839),
    "KSDF": StationSpec("KSDF", "SDF", "Louisville", -5, 38.1774, -85.7308),
    "KSEA": StationSpec("KSEA", "SEA", "Seattle", -8, 47.4447, -122.3144),
    "KSFO": StationSpec("KSFO", "SFO", "San Francisco", -8, 37.6196, -122.3656),
    "KTTN": StationSpec("KTTN", "TTN", "Trenton", -5, 40.2768, -74.8159),
}

SERIES_TO_ICAO: dict[str, str] = {
    "KXHIGHNY": "KNYC",
    "KXHIGHCHI": "KMDW",
    "KXHIGHMIA": "KMIA",
    "KXHIGHAUS": "KAUS",
    "KXHIGHLAX": "KLAX",
    "KXHIGHDEN": "KDEN",
    "KXHIGHPHIL": "KPHL",
    "KXHIGHPHI": "KPHL",
    "KXHIGHTATL": "KATL",
    "KXHIGHTBOS": "KBOS",
    "KXHIGHTDAL": "KDFW",
    "KXHIGHTDC": "KDCA",
    "KXHIGHTEWR": "KEWR",
    "KXHIGHTHOU": "KHOU",
    "KXHIGHHOU": "KHOU",
    "KXHIGHOU": "KHOU",
    "KXHIGHTLV": "KLAS",
    "KXHIGHTMIN": "KMSP",
    "KXHIGHTNOLA": "KMSY",
    "KXHIGHTOKC": "KOKC",
    "KXHIGHTPHX": "KPHX",
    "KXHIGHTSAN": "KSAN",
    "KXHIGHTSATX": "KSAT",
    "KXHIGHTSDF": "KSDF",
    "KXHIGHTSEA": "KSEA",
    "KXHIGHTSFO": "KSFO",
    "KXHIGHTTTN": "KTTN",
    "KXLOWTNYC": "KNYC",
    "KXLOWTCHI": "KMDW",
    "KXLOWTMIA": "KMIA",
    "KXLOWTAUS": "KAUS",
    "KXLOWTLAX": "KLAX",
    "KXLOWTDEN": "KDEN",
    "KXLOWTPHIL": "KPHL",
    "KXLOWTATL": "KATL",
    "KXLOWTBOS": "KBOS",
    "KXLOWTDAL": "KDFW",
    "KXLOWTDC": "KDCA",
    "KXLOWTEWR": "KEWR",
    "KXLOWTHOU": "KHOU",
    "KXLOWTLV": "KLAS",
    "KXLOWTMIN": "KMSP",
    "KXLOWTNOLA": "KMSY",
    "KXLOWTOKC": "KOKC",
    "KXLOWTPHX": "KPHX",
    "KXLOWTSAN": "KSAN",
    "KXLOWTSATX": "KSAT",
    "KXLOWTSDF": "KSDF",
    "KXLOWTSEA": "KSEA",
    "KXLOWTSFO": "KSFO",
    "KXLOWTTTN": "KTTN",
    "KXRAINNYCM": "KNYC",
    "KXRAINCHIM": "KMDW",
    "KXRAINMIAM": "KMIA",
    "KXRAINAUSM": "KAUS",
    "KXRAINLAXM": "KLAX",
    "KXRAINDENM": "KDEN",
    "KXRAINPHLM": "KPHL",
    "KXRAINSEAM": "KSEA",
    "KXRAINSFOM": "KSFO",
    "KXRAINHOUM": "KHOU",
    "KXRAINDALM": "KDFW",
}

DEFAULT_LIVE_HIGH_SERIES: tuple[str, ...] = (
    "KXHIGHNY",
    "KXHIGHCHI",
    "KXHIGHMIA",
    "KXHIGHAUS",
    "KXHIGHLAX",
    "KXHIGHDEN",
    "KXHIGHPHIL",
    "KXHIGHTATL",
    "KXHIGHTBOS",
    "KXHIGHTDAL",
    "KXHIGHTDC",
    "KXHIGHTHOU",
    "KXHIGHTLV",
    "KXHIGHTPHX",
    "KXHIGHTSAN",
    "KXHIGHTSEA",
    "KXHIGHTSFO",
)


def celsius_to_fahrenheit(temp_c: float) -> float:
    return temp_c * 9.0 / 5.0 + 32.0


def infer_weather_metric(series_ticker: str) -> WeatherMetric:
    upper = series_ticker.upper()
    if upper.startswith("KXLOW"):
        return "low"
    if upper.startswith("KXRAIN"):
        return "rain"
    return "high"


def resolve_station(series_ticker: str, rules_primary: str = "") -> StationSpec | None:
    upper = series_ticker.upper()
    icao = SERIES_TO_ICAO.get(upper)
    if icao and icao in STATIONS_BY_ICAO:
        return STATIONS_BY_ICAO[icao]
    match = _CLI_CODE_RE.search(rules_primary or "")
    if match:
        candidate = f"K{match.group(1)}"
        if candidate in STATIONS_BY_ICAO:
            return STATIONS_BY_ICAO[candidate]
    return None


def parse_event_date(event_ticker: str) -> dt.date | None:
    match = _EVENT_DATE_RE.search(event_ticker.upper())
    if not match:
        return None
    year = 2000 + int(match.group(1))
    month = _MONTHS.get(match.group(2))
    day = int(match.group(3))
    if month is None:
        return None
    return dt.date(year, month, day)


def climate_day_window_utc(target_date: dt.date, lst_utc_offset_hours: int) -> tuple[float, float]:
    lst = dt.timezone(dt.timedelta(hours=lst_utc_offset_hours))
    start_dt = dt.datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=lst)
    end_dt = start_dt + dt.timedelta(days=1)
    return start_dt.timestamp(), end_dt.timestamp()


def _signed_tenths_c(sign_digit: str, digits: str) -> float:
    val = int(digits) / 10.0
    return -val if sign_digit == "1" else val


@dataclass(frozen=True, slots=True)
class MetarRemarks:
    precise_temp_f: float | None
    six_hour_max_f: float | None
    six_hour_min_f: float | None
    twenty_four_hour_max_f: float | None
    twenty_four_hour_min_f: float | None
    hourly_precip_in: float | None


def parse_metar_remarks(raw_ob: str) -> MetarRemarks:
    if "RMK" not in raw_ob:
        return MetarRemarks(None, None, None, None, None, None)
    rmk = raw_ob.split("RMK", 1)[1]

    precise_f: float | None = None
    m_t = _TEMP_RMK_RE.search(rmk)
    if m_t:
        precise_f = celsius_to_fahrenheit(_signed_tenths_c(m_t.group(1), m_t.group(2)))

    six_max_f: float | None = None
    m_1 = _SIX_HR_MAX_RE.search(rmk)
    if m_1:
        six_max_f = celsius_to_fahrenheit(_signed_tenths_c(m_1.group(1), m_1.group(2)))

    six_min_f: float | None = None
    m_2 = _SIX_HR_MIN_RE.search(rmk)
    if m_2:
        six_min_f = celsius_to_fahrenheit(_signed_tenths_c(m_2.group(1), m_2.group(2)))

    max_24_f: float | None = None
    min_24_f: float | None = None
    m_4 = _TWENTY_FOUR_HR_RE.search(rmk)
    if m_4:
        max_24_f = celsius_to_fahrenheit(_signed_tenths_c(m_4.group(1), m_4.group(2)))
        min_24_f = celsius_to_fahrenheit(_signed_tenths_c(m_4.group(3), m_4.group(4)))

    precip_in: float | None = None
    m_p = _PRECIP_HR_RE.search(rmk)
    if m_p:
        precip_in = int(m_p.group(1)) / 100.0

    return MetarRemarks(
        precise_temp_f=precise_f,
        six_hour_max_f=six_max_f,
        six_hour_min_f=six_min_f,
        twenty_four_hour_max_f=max_24_f,
        twenty_four_hour_min_f=min_24_f,
        hourly_precip_in=precip_in,
    )


def _has_maintenance_flag(raw_ob: str) -> bool:
    return bool(_MAINT_FLAG_RE.search(raw_ob or ""))


@dataclass(frozen=True, slots=True)
class MetarObservation:
    icao: str
    obs_ts: float
    temp_f: float
    six_hour_max_f: float | None = None
    six_hour_min_f: float | None = None
    twenty_four_hour_max_f: float | None = None
    twenty_four_hour_min_f: float | None = None
    hourly_precip_in: float | None = None
    raw_ob: str = ""
    has_precise_temp: bool = True
    has_maintenance_flag: bool = False


@dataclass(frozen=True, slots=True)
class DailyObservationSummary:
    icao: str
    target_date: dt.date
    observed_max_f: float | None
    observed_min_f: float | None
    latest_temp_f: float | None
    latest_obs_ts: float | None
    obs_count: int
    has_24h_summary: bool
    total_precip_in: float
    has_sensor_anomaly: bool = False


def _is_isolated_temp_spike(
    in_day: Sequence[MetarObservation],
    idx: int,
) -> bool:
    obs = in_day[idx]
    prev_obs = in_day[idx - 1] if idx > 0 and 0.0 < (obs.obs_ts - in_day[idx - 1].obs_ts) <= 5400.0 else None
    next_obs = in_day[idx + 1] if idx + 1 < len(in_day) and 0.0 < (in_day[idx + 1].obs_ts - obs.obs_ts) <= 5400.0 else None
    bracket_thresh = 6.0 if not obs.has_precise_temp else 8.0
    if prev_obs is not None and next_obs is not None:
        dp = obs.temp_f - prev_obs.temp_f
        dn = obs.temp_f - next_obs.temp_f
        if (dp >= bracket_thresh and dn >= bracket_thresh) or (dp <= -bracket_thresh and dn <= -bracket_thresh):
            return True
    if not obs.has_precise_temp and (obs.has_maintenance_flag or _has_maintenance_flag(obs.raw_ob)):
        if prev_obs is not None and abs(obs.temp_f - prev_obs.temp_f) >= 7.5:
            return True
    return False


def summarize_climate_day(
    observations: Sequence[MetarObservation],
    target_date: dt.date,
    lst_utc_offset_hours: int,
) -> DailyObservationSummary:
    start_ts, end_ts = climate_day_window_utc(target_date, lst_utc_offset_hours)
    in_day = sorted(
        (o for o in observations if start_ts <= o.obs_ts < end_ts),
        key=lambda o: o.obs_ts,
    )

    max_candidates: list[float] = []
    min_candidates: list[float] = []
    total_precip = 0.0
    has_24h = False
    has_sensor_anomaly = False

    for idx, obs in enumerate(in_day):
        if obs.hourly_precip_in is not None:
            total_precip += obs.hourly_precip_in
        if _is_isolated_temp_spike(in_day, idx):
            has_sensor_anomaly = True
            continue
        max_candidates.append(obs.temp_f)
        min_candidates.append(obs.temp_f)
        if obs.obs_ts >= start_ts + 6 * 3600 - 900:
            if obs.six_hour_max_f is not None:
                max_candidates.append(obs.six_hour_max_f)
            if obs.six_hour_min_f is not None:
                min_candidates.append(obs.six_hour_min_f)

    confirmed_max = max(max_candidates) if max_candidates else None
    confirmed_min = min(min_candidates) if min_candidates else None
    has_full_day_obs = len(in_day) >= 20

    for obs in observations:
        if end_ts - 1800 <= obs.obs_ts <= end_ts + 1800:
            maint_or_anom = has_sensor_anomaly or obs.has_maintenance_flag or _has_maintenance_flag(obs.raw_ob)
            if obs.twenty_four_hour_max_f is not None:
                excess = (obs.twenty_four_hour_max_f - confirmed_max) if confirmed_max is not None else 0.0
                if confirmed_max is not None and (
                    (has_sensor_anomaly and excess > 3.0)
                    or (has_full_day_obs and (excess > 4.5 or (maint_or_anom and excess > 3.0)))
                ):
                    has_sensor_anomaly = True
                else:
                    max_candidates.append(obs.twenty_four_hour_max_f)
                    has_24h = True
            if obs.twenty_four_hour_min_f is not None:
                deficit = (confirmed_min - obs.twenty_four_hour_min_f) if confirmed_min is not None else 0.0
                if confirmed_min is not None and (
                    (has_sensor_anomaly and deficit > 3.0)
                    or (has_full_day_obs and (deficit > 4.5 or (maint_or_anom and deficit > 3.0)))
                ):
                    has_sensor_anomaly = True
                else:
                    min_candidates.append(obs.twenty_four_hour_min_f)
                    has_24h = True

    icao = observations[0].icao if observations else ""
    latest = in_day[-1] if in_day else None
    return DailyObservationSummary(
        icao=icao,
        target_date=target_date,
        observed_max_f=max(max_candidates) if max_candidates else None,
        observed_min_f=min(min_candidates) if min_candidates else None,
        latest_temp_f=latest.temp_f if latest else None,
        latest_obs_ts=latest.obs_ts if latest else None,
        obs_count=len(in_day),
        has_24h_summary=has_24h and not has_sensor_anomaly,
        total_precip_in=total_precip,
        has_sensor_anomaly=has_sensor_anomaly,
    )


@dataclass(frozen=True, slots=True)
class WeatherBracket:
    ticker: str
    event_ticker: str
    series_ticker: str
    metric: WeatherMetric
    strike_type: str
    floor_strike: float | None
    cap_strike: float | None
    yes_bid: float
    yes_ask: float
    close_ts: float = 0.0
    fee_type: str = "quadratic"
    fee_multiplier: float = 1.0
    lip_reward_day: float = 0.0

    @property
    def mid(self) -> float:
        return 0.5 * (self.yes_bid + self.yes_ask)

    @property
    def spread(self) -> float:
        return self.yes_ask - self.yes_bid

    @property
    def is_two_sided(self) -> bool:
        return 0.0 < self.yes_bid < self.yes_ask < 1.0


@dataclass(frozen=True, slots=True)
class HardBoundStatus:
    state: Literal["dead", "locked", "open"]
    guaranteed_prob: float | None
    confirmed_extreme: float | None


def evaluate_hard_bound(
    bracket: WeatherBracket,
    *,
    observed_max_f: float | None = None,
    observed_min_f: float | None = None,
    observed_precip_in: float | None = None,
    cli_rounding_buffer_f: float = 0.5,
) -> HardBoundStatus:
    if bracket.metric == "high" and observed_max_f is not None:
        confirmed = float(math.floor(observed_max_f - cli_rounding_buffer_f + 0.5 + 1e-9))
        st = bracket.strike_type
        if st == "less" and bracket.cap_strike is not None and confirmed >= bracket.cap_strike:
            return HardBoundStatus("dead", 0.0, confirmed)
        if st == "less_or_equal" and bracket.cap_strike is not None and confirmed > bracket.cap_strike:
            return HardBoundStatus("dead", 0.0, confirmed)
        if st == "between" and bracket.cap_strike is not None and confirmed > bracket.cap_strike:
            return HardBoundStatus("dead", 0.0, confirmed)
        if st == "greater" and bracket.floor_strike is not None and confirmed > bracket.floor_strike:
            return HardBoundStatus("locked", 1.0, confirmed)
        if st == "greater_or_equal" and bracket.floor_strike is not None and confirmed >= bracket.floor_strike:
            return HardBoundStatus("locked", 1.0, confirmed)
        return HardBoundStatus("open", None, confirmed)

    if bracket.metric == "low" and observed_min_f is not None:
        confirmed = float(math.ceil(observed_min_f + cli_rounding_buffer_f - 0.5 - 1e-9))
        st = bracket.strike_type
        if st == "greater" and bracket.floor_strike is not None and confirmed <= bracket.floor_strike:
            return HardBoundStatus("dead", 0.0, confirmed)
        if st == "greater_or_equal" and bracket.floor_strike is not None and confirmed < bracket.floor_strike:
            return HardBoundStatus("dead", 0.0, confirmed)
        if st == "between" and bracket.floor_strike is not None and confirmed < bracket.floor_strike:
            return HardBoundStatus("dead", 0.0, confirmed)
        if st == "less" and bracket.cap_strike is not None and confirmed < bracket.cap_strike:
            return HardBoundStatus("locked", 1.0, confirmed)
        if st == "less_or_equal" and bracket.cap_strike is not None and confirmed <= bracket.cap_strike:
            return HardBoundStatus("locked", 1.0, confirmed)
        return HardBoundStatus("open", None, confirmed)

    if bracket.metric == "rain" and observed_precip_in is not None:
        st = bracket.strike_type
        if st == "greater" and bracket.floor_strike is not None and observed_precip_in > bracket.floor_strike:
            return HardBoundStatus("locked", 1.0, observed_precip_in)
        if st == "greater_or_equal" and bracket.floor_strike is not None and observed_precip_in >= bracket.floor_strike:
            return HardBoundStatus("locked", 1.0, observed_precip_in)
        return HardBoundStatus("open", None, observed_precip_in)

    return HardBoundStatus("open", None, None)


def bracket_fair_probability(
    bracket: WeatherBracket,
    *,
    observed_max_f: float | None = None,
    observed_min_f: float | None = None,
    observed_precip_in: float | None = None,
    forecast_remaining_temps_f: Sequence[float] = (),
    remaining_hours: float = 0.0,
    base_sigma_f: float = 2.5,
    post_day_sigma_f: float = 0.35,
    has_24h_summary: bool = False,
    cli_rounding_buffer_f: float = 0.5,
    forecast_missing: bool = False,
) -> tuple[float, HardBoundStatus, float]:
    bound = evaluate_hard_bound(
        bracket,
        observed_max_f=observed_max_f,
        observed_min_f=observed_min_f,
        observed_precip_in=observed_precip_in,
        cli_rounding_buffer_f=cli_rounding_buffer_f,
    )
    if bound.guaranteed_prob is not None:
        return bound.guaranteed_prob, bound, 0.0
    if forecast_missing:
        return bracket.mid, bound, base_sigma_f

    sigma_obs = 0.15 if has_24h_summary else post_day_sigma_f

    if bracket.metric == "high":
        has_rem = remaining_hours > 0.0 and len(forecast_remaining_temps_f) > 0
        if has_rem:
            mu_rem = max(forecast_remaining_temps_f)
            sigma_rem = max(0.6, min(base_sigma_f, base_sigma_f * math.sqrt(remaining_hours / 12.0)))
        elif forecast_remaining_temps_f and observed_max_f is None:
            has_rem = True
            mu_rem = max(forecast_remaining_temps_f)
            sigma_rem = base_sigma_f
        elif observed_max_f is None:
            return bracket.mid, bound, base_sigma_f
        else:
            mu_rem = observed_max_f
            sigma_rem = sigma_obs

        def cdf_high(x: float) -> float:
            p_obs = 1.0
            if observed_max_f is not None:
                if x <= observed_max_f - cli_rounding_buffer_f + 1e-9:
                    return 0.0
                p_obs = norm_cdf((x - observed_max_f) / sigma_obs)
            p_rem = norm_cdf((x - mu_rem) / sigma_rem) if has_rem else 1.0
            return p_obs * p_rem

        return _eval_discrete_bracket(bracket, cdf_high), bound, (sigma_rem if has_rem else sigma_obs)

    if bracket.metric == "low":
        has_rem = remaining_hours > 0.0 and len(forecast_remaining_temps_f) > 0
        if has_rem:
            mu_rem = min(forecast_remaining_temps_f)
            sigma_rem = max(0.6, min(base_sigma_f, base_sigma_f * math.sqrt(remaining_hours / 24.0)))
        elif forecast_remaining_temps_f and observed_min_f is None:
            has_rem = True
            mu_rem = min(forecast_remaining_temps_f)
            sigma_rem = base_sigma_f
        elif observed_min_f is None:
            return bracket.mid, bound, base_sigma_f
        else:
            mu_rem = observed_min_f
            sigma_rem = sigma_obs

        def cdf_low(x: float) -> float:
            surv_obs = 1.0
            if observed_min_f is not None:
                if x >= observed_min_f + cli_rounding_buffer_f - 1e-9:
                    return 1.0
                surv_obs = 1.0 - norm_cdf((x - observed_min_f) / sigma_obs)
            surv_rem = (1.0 - norm_cdf((x - mu_rem) / sigma_rem)) if has_rem else 1.0
            return 1.0 - surv_obs * surv_rem

        return _eval_discrete_bracket(bracket, cdf_low), bound, (sigma_rem if has_rem else sigma_obs)

    return bracket.mid, bound, 0.0


def _eval_discrete_bracket(bracket: WeatherBracket, cdf) -> float:
    st = bracket.strike_type
    if st == "less" and bracket.cap_strike is not None:
        return max(0.0, min(1.0, cdf(bracket.cap_strike - 0.5)))
    if st == "less_or_equal" and bracket.cap_strike is not None:
        return max(0.0, min(1.0, cdf(bracket.cap_strike + 0.5)))
    if st == "greater" and bracket.floor_strike is not None:
        return max(0.0, min(1.0, 1.0 - cdf(bracket.floor_strike + 0.5)))
    if st == "greater_or_equal" and bracket.floor_strike is not None:
        return max(0.0, min(1.0, 1.0 - cdf(bracket.floor_strike - 0.5)))
    if st == "between" and bracket.floor_strike is not None and bracket.cap_strike is not None:
        return max(0.0, min(1.0, cdf(bracket.cap_strike + 0.5) - cdf(bracket.floor_strike - 0.5)))
    raise ValueError(f"unsupported bracket bounds: {bracket.strike_type!r} {bracket.floor_strike} {bracket.cap_strike}")


@dataclass(frozen=True, slots=True)
class WeatherSignal:
    ticker: str
    event_ticker: str
    series_ticker: str
    icao: str
    strike_type: str
    floor_strike: float | None
    cap_strike: float | None
    fair_prob: float
    market_bid: float
    market_ask: float
    edge_vs_mid: float
    hard_bound_state: Literal["dead", "locked", "open"]
    is_stale_quote: bool
    favorite_side: Literal["yes", "no"] | None
    favorite_maker_bid: float | None
    favorite_ev_per_contract: float
    lip_reward_day: float


@dataclass(frozen=True, slots=True)
class WeatherEventReport:
    event_ticker: str
    series_ticker: str
    icao: str
    target_date: dt.date
    observed_max_f: float | None
    observed_min_f: float | None
    forecast_rem_max_f: float | None
    forecast_rem_min_f: float | None
    remaining_hours: float
    sigma_f: float
    signals: list[WeatherSignal]
    has_sensor_anomaly: bool = False
    ladder_gap: float = 0.0
    forecast_problem: str | None = None


def missing_forecasts(reports: Sequence[WeatherEventReport]) -> dict[str, str]:
    return {rep.icao: rep.forecast_problem for rep in reports if rep.forecast_problem}


def evaluate_weather_event(
    brackets: Sequence[WeatherBracket],
    station: StationSpec,
    target_date: dt.date,
    summary: DailyObservationSummary,
    *,
    now_ts: float,
    forecast_hourly: Sequence[tuple[float, float]] = (),
    min_edge: float = 0.05,
    favorite_min_prob: float = 0.85,
    favorite_edge_margin: float = 0.02,
    cli_rounding_buffer_f: float = 0.5,
    forecast_error: str | None = None,
) -> WeatherEventReport:
    start_ts, end_ts = climate_day_window_utc(target_date, station.lst_utc_offset_hours)
    remaining_hours = max(0.0, (end_ts - max(now_ts, start_ts)) / 3600.0)
    rem_temps = [temp_f for ts, temp_f in forecast_hourly if max(now_ts, start_ts) - 1800 <= ts < end_ts]
    day_ends_before_the_next_hourly_point = bool(forecast_hourly) and remaining_hours <= 1.0
    forecast_problem: str | None = None
    if remaining_hours > 0.0 and not rem_temps and not day_ends_before_the_next_hourly_point:
        forecast_problem = forecast_error or "no hourly forecast covers the rest of the day"

    signals: list[WeatherSignal] = []
    used_sigma = 0.0
    ladder_gap = 0.0

    for b in brackets:
        fair, bound, sigma = bracket_fair_probability(
            b,
            observed_max_f=summary.observed_max_f,
            observed_min_f=summary.observed_min_f,
            observed_precip_in=summary.total_precip_in,
            forecast_remaining_temps_f=rem_temps,
            remaining_hours=remaining_hours,
            has_24h_summary=summary.has_24h_summary,
            cli_rounding_buffer_f=cli_rounding_buffer_f,
            forecast_missing=forecast_problem is not None,
        )
        is_our_estimate = forecast_problem is None or bound.guaranteed_prob is not None
        if sigma > used_sigma:
            used_sigma = sigma

        edge = fair - b.mid
        if b.is_two_sided:
            gap = abs(edge)
            if gap > ladder_gap:
                ladder_gap = gap
        hard_violation = (
            (bound.state == "dead" and b.yes_bid > 0.0)
            or (bound.state == "locked" and 0.0 < b.yes_ask < 0.99)
        )
        is_stale = hard_violation or abs(edge) >= min_edge

        fav_side: Literal["yes", "no"] | None = None
        fav_bid: float | None = None
        fav_ev = 0.0
        if is_our_estimate and fair >= favorite_min_prob:
            raw_bid = math.floor((fair - favorite_edge_margin) * 100.0 + 1e-9) / 100.0
            cand = min(0.99, max(0.01, raw_bid))
            ev = fair - cand - fee_per_contract(cand, True, b.fee_type, b.fee_multiplier)
            if ev > 0.0 and cand >= 0.85:
                fav_side, fav_bid, fav_ev = "yes", cand, ev
        elif is_our_estimate and (1.0 - fair) >= favorite_min_prob:
            p_no = 1.0 - fair
            raw_bid = math.floor((p_no - favorite_edge_margin) * 100.0 + 1e-9) / 100.0
            cand = min(0.99, max(0.01, raw_bid))
            ev = p_no - cand - fee_per_contract(cand, True, b.fee_type, b.fee_multiplier)
            if ev > 0.0 and cand >= 0.85:
                fav_side, fav_bid, fav_ev = "no", cand, ev

        signals.append(
            WeatherSignal(
                ticker=b.ticker,
                event_ticker=b.event_ticker,
                series_ticker=b.series_ticker,
                icao=station.icao,
                strike_type=b.strike_type,
                floor_strike=b.floor_strike,
                cap_strike=b.cap_strike,
                fair_prob=fair,
                market_bid=b.yes_bid,
                market_ask=b.yes_ask,
                edge_vs_mid=edge,
                hard_bound_state=bound.state,
                is_stale_quote=is_stale,
                favorite_side=fav_side,
                favorite_maker_bid=fav_bid,
                favorite_ev_per_contract=fav_ev,
                lip_reward_day=b.lip_reward_day,
            )
        )

    return WeatherEventReport(
        event_ticker=brackets[0].event_ticker if brackets else "",
        series_ticker=brackets[0].series_ticker if brackets else "",
        icao=station.icao,
        target_date=target_date,
        observed_max_f=summary.observed_max_f,
        observed_min_f=summary.observed_min_f,
        forecast_rem_max_f=max(rem_temps) if rem_temps else None,
        forecast_rem_min_f=min(rem_temps) if rem_temps else None,
        remaining_hours=remaining_hours,
        sigma_f=used_sigma,
        signals=signals,
        has_sensor_anomaly=summary.has_sensor_anomaly,
        ladder_gap=ladder_gap,
        forecast_problem=forecast_problem,
    )


def fetch_metar_observations(
    icaos: Sequence[str],
    *,
    hours: int = 36,
    http: httpx.Client | None = None,
) -> dict[str, list[MetarObservation]]:
    unique = sorted({code.upper() for code in icaos})
    if not unique:
        return {}
    owns = http is None
    client = http or httpx.Client(timeout=15.0, headers=NWS_HEADERS)
    out: dict[str, list[MetarObservation]] = {code: [] for code in unique}
    chunk_size = max(1, min(4, 150 // max(hours, 1)))
    try:
        queue: list[list[str]] = [unique[i : i + chunk_size] for i in range(0, len(unique), chunk_size)]
        while queue:
            chunk = queue.pop(0)
            rows = None
            for _ in range(2):
                try:
                    r = client.get(
                        "https://aviationweather.gov/api/data/metar",
                        params={"ids": ",".join(chunk), "format": "json", "hours": hours},
                    )
                    r.raise_for_status()
                    rows = r.json() or []
                    break
                except httpx.HTTPError:
                    continue
            if rows is None:
                for fallback_icao in chunk:
                    try:
                        out[fallback_icao].extend(fetch_nws_observations(fallback_icao, limit=48, http=client))
                    except Exception:
                        continue
                continue
            if len(rows) >= 380 and len(chunk) > 1:
                mid = len(chunk) // 2
                queue.insert(0, chunk[mid:])
                queue.insert(0, chunk[:mid])
                continue
            for row in rows:
                icao = (row.get("icaoId") or "").upper()
                if icao not in out:
                    continue
                raw_ob = row.get("rawOb") or ""
                remarks = parse_metar_remarks(raw_ob)
                temp_c = row.get("temp")
                if remarks.precise_temp_f is not None:
                    temp_f = remarks.precise_temp_f
                elif temp_c is not None:
                    temp_f = celsius_to_fahrenheit(float(temp_c))
                else:
                    continue
                obs_ts = float(row.get("obsTime") or 0.0)
                if obs_ts <= 0.0 and row.get("reportTime"):
                    obs_ts = dt.datetime.fromisoformat(row["reportTime"].replace("Z", "+00:00")).timestamp()
                out[icao].append(
                    MetarObservation(
                        icao=icao,
                        obs_ts=obs_ts,
                        temp_f=temp_f,
                        six_hour_max_f=remarks.six_hour_max_f,
                        six_hour_min_f=remarks.six_hour_min_f,
                        twenty_four_hour_max_f=remarks.twenty_four_hour_max_f,
                        twenty_four_hour_min_f=remarks.twenty_four_hour_min_f,
                        hourly_precip_in=remarks.hourly_precip_in,
                        raw_ob=raw_ob,
                        has_precise_temp=remarks.precise_temp_f is not None,
                        has_maintenance_flag=_has_maintenance_flag(raw_ob),
                    )
                )
    finally:
        if owns:
            client.close()
    return out


def fetch_nws_observations(
    icao: str,
    *,
    limit: int = 48,
    http: httpx.Client | None = None,
) -> list[MetarObservation]:
    owns = http is None
    client = http or httpx.Client(timeout=15.0, headers=NWS_HEADERS)
    out: list[MetarObservation] = []
    try:
        r = client.get(f"https://api.weather.gov/stations/{icao.upper()}/observations", params={"limit": limit})
        r.raise_for_status()
        for feat in r.json().get("features") or []:
            props = feat.get("properties") or {}
            ts_str = props.get("timestamp")
            raw_ob = props.get("rawMessage") or ""
            remarks = parse_metar_remarks(raw_ob)
            temp_val = (props.get("temperature") or {}).get("value")
            if remarks.precise_temp_f is not None:
                temp_f = remarks.precise_temp_f
            elif temp_val is not None:
                temp_f = celsius_to_fahrenheit(float(temp_val))
            else:
                continue
            obs_ts = dt.datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp() if ts_str else 0.0
            out.append(
                MetarObservation(
                    icao=icao.upper(),
                    obs_ts=obs_ts,
                    temp_f=temp_f,
                    six_hour_max_f=remarks.six_hour_max_f,
                    six_hour_min_f=remarks.six_hour_min_f,
                    twenty_four_hour_max_f=remarks.twenty_four_hour_max_f,
                    twenty_four_hour_min_f=remarks.twenty_four_hour_min_f,
                    hourly_precip_in=remarks.hourly_precip_in,
                    raw_ob=raw_ob,
                    has_precise_temp=remarks.precise_temp_f is not None,
                    has_maintenance_flag=_has_maintenance_flag(raw_ob),
                )
            )
    finally:
        if owns:
            client.close()
    return out


def fetch_nws_hourly_forecast(
    lat: float,
    lon: float,
    *,
    http: httpx.Client | None = None,
) -> list[tuple[float, float]]:
    owns = http is None
    client = http or httpx.Client(timeout=15.0, headers=NWS_HEADERS)
    try:
        pt = client.get(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}")
        pt.raise_for_status()
        hourly_url = pt.json()["properties"]["forecastHourly"]
        fc = client.get(hourly_url)
        fc.raise_for_status()
        out: list[tuple[float, float]] = []
        for period in fc.json()["properties"]["periods"]:
            ts = dt.datetime.fromisoformat(period["startTime"]).timestamp()
            temp = float(period["temperature"])
            if period.get("temperatureUnit") == "C":
                temp = celsius_to_fahrenheit(temp)
            out.append((ts, temp))
        return out
    finally:
        if owns:
            client.close()


def merge_realtime_observations(
    base: Sequence[MetarObservation],
    realtime: Sequence[MetarObservation],
    *,
    dedupe_window_s: float = 120.0,
) -> list[MetarObservation]:
    merged = list(base)
    for obs in realtime:
        if any(abs(existing.obs_ts - obs.obs_ts) <= dedupe_window_s for existing in merged):
            continue
        merged.append(obs)
    merged.sort(key=lambda o: o.obs_ts)
    return merged


def scan_live_weather(
    client: KalshiClient | None = None,
    *,
    series_tickers: Sequence[str] = DEFAULT_LIVE_HIGH_SERIES,
    include_lip: bool = True,
    fetch_forecasts: bool = True,
    min_edge: float = 0.05,
    favorite_min_prob: float = 0.85,
    cli_rounding_buffer_f: float = 0.5,
    merge_nws_realtime: bool = True,
) -> list[WeatherEventReport]:
    owns_client = client is None
    kalshi = client or KalshiClient()
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
    reports: list[WeatherEventReport] = []

    try:
        programs: dict[str, Program] = load_programs(kalshi) if include_lip else {}
        raw_events: list[tuple[str, StationSpec, dt.date, list[WeatherBracket]]] = []
        icaos_needed: set[str] = set()

        for series_ticker in series_tickers:
            metric = infer_weather_metric(series_ticker)
            for ev in kalshi.events(status="open", series_ticker=series_ticker, with_nested_markets=True):
                mkts = [m for m in ev.get("markets") or [] if m.get("status") == "active"]
                if not mkts:
                    continue
                station = resolve_station(series_ticker, mkts[0].get("rules_primary") or "")
                target_date = parse_event_date(ev["event_ticker"])
                if station is None or target_date is None:
                    continue
                icaos_needed.add(station.icao)
                brackets: list[WeatherBracket] = []
                for m in mkts:
                    prog = programs.get(m["ticker"])
                    close_raw = m.get("close_time") or ""
                    close_ts = (
                        dt.datetime.fromisoformat(close_raw.replace("Z", "+00:00")).timestamp()
                        if close_raw
                        else 0.0
                    )
                    brackets.append(
                        WeatherBracket(
                            ticker=m["ticker"],
                            event_ticker=ev["event_ticker"],
                            series_ticker=series_ticker,
                            metric=metric,
                            strike_type=m.get("strike_type") or "",
                            floor_strike=float(m["floor_strike"]) if m.get("floor_strike") is not None else None,
                            cap_strike=float(m["cap_strike"]) if m.get("cap_strike") is not None else None,
                            yes_bid=dollars(m.get("yes_bid_dollars")),
                            yes_ask=dollars(m.get("yes_ask_dollars")),
                            close_ts=close_ts,
                            lip_reward_day=prog.reward_day if prog else 0.0,
                        )
                    )
                raw_events.append((series_ticker, station, target_date, brackets))

        with httpx.Client(timeout=15.0, headers=NWS_HEADERS) as http:
            metars = fetch_metar_observations(sorted(icaos_needed), hours=48, http=http)
            if merge_nws_realtime:
                late_icaos: set[str] = set()
                for _, station, target_date, _ in raw_events:
                    start_ts, end_ts = climate_day_window_utc(target_date, station.lst_utc_offset_hours)
                    rem_h = (end_ts - max(now_ts, start_ts)) / 3600.0
                    if 0.0 < rem_h <= 8.0 and now_ts >= start_ts:
                        late_icaos.add(station.icao)
                for icao in sorted(late_icaos):
                    try:
                        rt_obs = fetch_nws_observations(icao, limit=24, http=http)
                        if rt_obs:
                            metars[icao] = merge_realtime_observations(metars.get(icao) or [], rt_obs)
                    except Exception:
                        continue
            forecast_cache: dict[str, list[tuple[float, float]]] = {}
            forecast_errors: dict[str, str] = {}
            if fetch_forecasts:
                for icao in sorted(icaos_needed):
                    st = STATIONS_BY_ICAO[icao]
                    try:
                        forecast_cache[icao] = fetch_nws_hourly_forecast(st.lat, st.lon, http=http)
                    except Exception as exc:
                        forecast_errors[icao] = repr(exc)[:300]

            for _, station, target_date, brackets in raw_events:
                obs_list = metars.get(station.icao) or []
                summary = summarize_climate_day(obs_list, target_date, station.lst_utc_offset_hours)
                reports.append(
                    evaluate_weather_event(
                        brackets,
                        station,
                        target_date,
                        summary,
                        now_ts=now_ts,
                        forecast_hourly=forecast_cache.get(station.icao) or (),
                        forecast_error=forecast_errors.get(station.icao),
                        min_edge=min_edge,
                        favorite_min_prob=favorite_min_prob,
                        cli_rounding_buffer_f=cli_rounding_buffer_f,
                    )
                )
    finally:
        if owns_client:
            kalshi.close()

    return reports


OPEN_METEO_ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"


@dataclass(frozen=True, slots=True)
class EnsembleForecast:
    icao: str
    target_date: dt.date
    model: str
    fetched_ts: float
    member_count: int
    mean_f: float
    std_f: float
    p10_f: float
    p25_f: float
    p50_f: float
    p75_f: float
    p90_f: float
    min_f: float
    max_f: float
    members_f: tuple[float, ...]


def _quantile_sorted(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    if len(vals) == 1:
        return float(vals[0])
    pos = max(0.0, min(1.0, q)) * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(vals[lo])
    frac = pos - lo
    return float(vals[lo]) * (1.0 - frac) + float(vals[hi]) * frac


def parse_open_meteo_ensemble(
    payload: dict | list,
    stations: Sequence[StationSpec],
    *,
    model: str = "ecmwf_ifs025",
    fetched_ts: float | None = None,
) -> list[EnsembleForecast]:
    """Parse Open-Meteo batched or single-station ensemble JSON into EnsembleForecast rows."""
    ts_now = dt.datetime.now(dt.timezone.utc).timestamp() if fetched_ts is None else float(fetched_ts)
    items = payload if isinstance(payload, list) else [payload]
    out: list[EnsembleForecast] = []
    for station, item in zip(stations, items):
        if not isinstance(item, dict):
            continue
        daily = item.get("daily") or {}
        dates = daily.get("time") or []
        member_keys = sorted(k for k in daily.keys() if k.startswith("temperature_2m_max"))
        if not dates or not member_keys:
            continue
        for day_idx, date_str in enumerate(dates):
            try:
                tdate = dt.date.fromisoformat(str(date_str))
            except ValueError:
                continue
            vals: list[float] = []
            for k in member_keys:
                series = daily.get(k)
                if isinstance(series, list) and day_idx < len(series) and series[day_idx] is not None:
                    vals.append(float(series[day_idx]))
            if not vals:
                continue
            vals.sort()
            n = len(vals)
            mean_v = sum(vals) / n
            var_v = sum((x - mean_v) ** 2 for x in vals) / max(1, n - 1) if n > 1 else 0.0
            out.append(
                EnsembleForecast(
                    icao=station.icao,
                    target_date=tdate,
                    model=model,
                    fetched_ts=ts_now,
                    member_count=n,
                    mean_f=round(mean_v, 3),
                    std_f=round(math.sqrt(var_v), 3),
                    p10_f=round(_quantile_sorted(vals, 0.10), 3),
                    p25_f=round(_quantile_sorted(vals, 0.25), 3),
                    p50_f=round(_quantile_sorted(vals, 0.50), 3),
                    p75_f=round(_quantile_sorted(vals, 0.75), 3),
                    p90_f=round(_quantile_sorted(vals, 0.90), 3),
                    min_f=round(vals[0], 3),
                    max_f=round(vals[-1], 3),
                    members_f=tuple(round(v, 2) for v in vals),
                )
            )
    return out


def fetch_open_meteo_ensembles(
    stations: Sequence[StationSpec],
    *,
    model: str = "ecmwf_ifs025",
    forecast_days: int = 3,
    http: httpx.Client | None = None,
) -> list[EnsembleForecast]:
    """Fetch 51-member ECMWF IFS daily-max ensembles for all stations in one HTTP call."""
    unique: list[StationSpec] = []
    seen: set[str] = set()
    for st in stations:
        if st.icao not in seen:
            seen.add(st.icao)
            unique.append(st)
    if not unique:
        return []
    owns = http is None
    client = http or httpx.Client(timeout=20.0, headers={"User-Agent": NWS_HEADERS["User-Agent"]})
    try:
        r = client.get(
            OPEN_METEO_ENSEMBLE_URL,
            params={
                "latitude": ",".join(f"{s.lat:.4f}" for s in unique),
                "longitude": ",".join(f"{s.lon:.4f}" for s in unique),
                "daily": "temperature_2m_max",
                "temperature_unit": "fahrenheit",
                "timezone": "auto",
                "forecast_days": int(forecast_days),
                "models": model,
            },
        )
        r.raise_for_status()
        return parse_open_meteo_ensemble(r.json(), unique, model=model)
    finally:
        if owns:
            client.close()


def ensemble_bracket_prob(
    members_f: Sequence[float],
    strike_type: str,
    floor_strike: float | None,
    cap_strike: float | None,
    *,
    bias_f: float = 0.0,
    kernel_sigma_f: float = 1.0,
) -> float:
    """Smooth Gaussian-kernel mixture probability over bias-corrected ensemble members.

    Applies continuity correction (+0.5 / -0.5 °F) matching NWS CLI integer rounding
    and averages normal CDFs centered at `(member - bias_f)` with bandwidth `kernel_sigma_f`.
    """
    if not members_f:
        return 0.0
    bw = max(0.25, float(kernel_sigma_f))
    total = 0.0
    for m in members_f:
        mu = float(m) - float(bias_f)
        if strike_type in ("greater", "greater_or_equal"):
            if floor_strike is None:
                raise ValueError("floor_strike required for greater strike_type")
            edge = floor_strike + 0.5 if strike_type == "greater" else floor_strike - 0.5
            p = 1.0 - norm_cdf((edge - mu) / bw)
        elif strike_type in ("less", "less_or_equal"):
            if cap_strike is None:
                raise ValueError("cap_strike required for less strike_type")
            edge = cap_strike - 0.5 if strike_type == "less" else cap_strike + 0.5
            p = norm_cdf((edge - mu) / bw)
        elif strike_type == "between":
            if floor_strike is None or cap_strike is None:
                raise ValueError("floor_strike and cap_strike required for between strike_type")
            lo_edge = floor_strike - 0.5
            hi_edge = cap_strike + 0.5
            p = max(0.0, norm_cdf((hi_edge - mu) / bw) - norm_cdf((lo_edge - mu) / bw))
        else:
            raise ValueError(f"unsupported strike_type: {strike_type!r}")
        total += p
    return max(0.0, min(1.0, total / len(members_f)))


@dataclass(frozen=True, slots=True)
class StationCalibration:
    """Empirical per-station bias and ensemble spread inflation fit vs NWS CLI actuals."""

    icao: str
    samples: int
    bias_f: float
    spread_scale: float
    mae_f: float


def calibrate_station_ensemble(
    members_f: Sequence[float],
    *,
    bias_f: float = 0.0,
    spread_scale: float = 1.0,
) -> tuple[float, ...]:
    """Debias and inflate/deflate an NWP ensemble around its mean for a specific station."""
    if not members_f:
        return ()
    vals = [float(x) for x in members_f]
    mean_v = sum(vals) / len(vals)
    scale = max(0.25, float(spread_scale))
    adj_mean = mean_v - float(bias_f)
    return tuple(round(adj_mean + scale * (x - mean_v), 3) for x in vals)


def fit_station_calibration(
    icao: str,
    observations: Sequence[tuple[float, Sequence[float]]],
    *,
    min_spread_scale: float = 1.0,
    max_spread_scale: float = 3.0,
) -> StationCalibration:
    """Fit additive station bias (`mean(ens_mean - actual)`) and spread inflation from `(actual_f, members_f)` pairs."""
    if not observations:
        return StationCalibration(icao=icao, samples=0, bias_f=0.0, spread_scale=1.0, mae_f=0.0)
    errors: list[float] = []
    ens_vars: list[float] = []
    for actual_f, members in observations:
        if not members:
            continue
        vals = [float(m) for m in members]
        mu = sum(vals) / len(vals)
        errors.append(mu - float(actual_f))
        if len(vals) > 1:
            ens_vars.append(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1))
    if not errors:
        return StationCalibration(icao=icao, samples=0, bias_f=0.0, spread_scale=1.0, mae_f=0.0)
    n = len(errors)
    bias = sum(errors) / n
    residuals = [e - bias for e in errors]
    mae = sum(abs(e) for e in errors) / n
    res_var = sum(r * r for r in residuals) / max(1, n - 1) if n > 1 else (residuals[0] ** 2)
    mean_ens_var = (sum(ens_vars) / len(ens_vars)) if ens_vars else 0.0
    raw_scale = math.sqrt(res_var / mean_ens_var) if mean_ens_var > 1e-6 else 1.0
    spread_scale = max(min_spread_scale, min(max_spread_scale, raw_scale))
    return StationCalibration(
        icao=icao,
        samples=n,
        bias_f=round(bias, 3),
        spread_scale=round(spread_scale, 3),
        mae_f=round(mae, 3),
    )
