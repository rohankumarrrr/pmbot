"""Zero-leakage empirical calibration harness for multi-system weather ensembles.

Evaluates stored point-in-time Open-Meteo ensemble forecasts (`sbe_weather_ensembles`:
ECMWF IFS 51, ECMWF AIFS 51, NOAA GEFS 31, NOAA AIGEFS 31 = 164 members) against
finalized Kalshi NWS CLI binary markets and realized station daily highs:

- Enforces strict point-in-time cutoffs (`day_ahead` = 00:00 LST, `morning` = 08:00 LST,
  `midday` = 12:00 LST) for both ensemble snapshots and Kalshi market mids (no label leakage).
- Measures per-model bias (°F), MAE, RMSE, spread-skill ratio (`mean_std / RMSE`, where
  `< 1.0` quantifies AI/NWP under-dispersion), and empirical 80% interval (`[p10, p90]`) coverage.
- Scores exact binary bracket Brier scores against matched point-in-time Kalshi market mids
  using `ensemble_bracket_prob()` and fits per-station `StationCalibration` parameters.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Literal, Mapping, Sequence

from .weather_anchor import (
    STATIONS_BY_ICAO,
    StationCalibration,
    climate_day_window_utc,
    ensemble_bracket_prob,
    fit_station_calibration,
)

Horizon = Literal["day_ahead", "morning", "midday"]

HORIZON_LOCAL_HOURS: dict[Horizon, float] = {
    "day_ahead": 0.0,
    "morning": 8.0,
    "midday": 12.0,
}


@dataclass(frozen=True, slots=True)
class EnsembleSnapshot:
    ts: float
    icao: str
    target_date: str
    model: str
    members_f: tuple[float, ...]
    mean_f: float
    std_f: float
    p10_f: float
    p50_f: float
    p90_f: float


@dataclass(frozen=True, slots=True)
class SettledWeatherMarket:
    ticker: str
    event_ticker: str
    icao: str
    target_date: str
    strike_type: str
    floor_strike: float | None
    cap_strike: float | None
    result: Literal["yes", "no"]


@dataclass(frozen=True, slots=True)
class ModelCalibrationSummary:
    model: str
    horizon: Horizon
    city_days: int
    bias_f: float
    mae_f: float
    rmse_f: float
    mean_std_f: float
    spread_skill_ratio: float
    pi80_coverage: float
    markets_scored: int
    brier_model: float | None
    matched_market_count: int
    brier_model_matched: float | None
    brier_market_matched: float | None
    brier_diff_vs_market: float | None


def cutoff_ts_for_horizon(target_date: str, icao: str, horizon: Horizon) -> float:
    """Return strict UTC unix timestamp cutoff for `(target_date, icao, horizon)`."""
    if horizon not in HORIZON_LOCAL_HOURS:
        raise ValueError(f"unsupported horizon: {horizon!r}")
    station = STATIONS_BY_ICAO.get(icao)
    offset_h = station.lst_utc_offset_hours if station is not None else -5
    day_start_utc, _ = climate_day_window_utc(dt.date.fromisoformat(target_date), offset_h)
    return day_start_utc + HORIZON_LOCAL_HOURS[horizon] * 3600.0


def _quantile_sorted(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    if len(vals) == 1:
        return float(vals[0])
    pos = max(0.0, min(1.0, q)) * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(vals) - 1, lo + 1)
    frac = pos - lo
    return float(vals[lo] * (1.0 - frac) + vals[hi] * frac)


def _snapshot_from_members(
    *,
    ts: float,
    icao: str,
    target_date: str,
    model: str,
    members: Sequence[float],
) -> EnsembleSnapshot:
    vals = sorted(float(x) for x in members)
    n = len(vals)
    mean_f = sum(vals) / n
    var_f = sum((x - mean_f) ** 2 for x in vals) / max(1, n - 1) if n > 1 else 0.0
    return EnsembleSnapshot(
        ts=ts,
        icao=icao,
        target_date=target_date,
        model=model,
        members_f=tuple(vals),
        mean_f=mean_f,
        std_f=math.sqrt(var_f),
        p10_f=_quantile_sorted(vals, 0.10),
        p50_f=_quantile_sorted(vals, 0.50),
        p90_f=_quantile_sorted(vals, 0.90),
    )


def select_point_in_time_ensembles(
    con: sqlite3.Connection,
    horizon: Horizon,
    *,
    max_target_date: str | None = None,
) -> dict[tuple[str, str, str], EnsembleSnapshot]:
    """Load latest strictly pre-cutoff snapshot per `(icao, target_date, model)`."""
    sql = """
        SELECT ts, icao, target_date, model, mean_f, std_f, p10_f, p50_f, p90_f, members_json
        FROM sbe_weather_ensembles
    """
    params: list[Any] = []
    if max_target_date is not None:
        sql += " WHERE target_date <= ?"
        params.append(max_target_date)
    sql += " ORDER BY ts ASC"

    chosen: dict[tuple[str, str, str], EnsembleSnapshot] = {}
    for row in con.execute(sql, params):
        ts = float(row[0])
        icao = str(row[1])
        target_date = str(row[2])
        model = str(row[3])
        cutoff = cutoff_ts_for_horizon(target_date, icao, horizon)
        if ts > cutoff:
            continue
        try:
            members = tuple(float(x) for x in json.loads(row[9] or "[]"))
        except (TypeError, ValueError):
            members = ()
        if not members:
            continue
        chosen[(icao, target_date, model)] = EnsembleSnapshot(
            ts=ts,
            icao=icao,
            target_date=target_date,
            model=model,
            members_f=members,
            mean_f=float(row[4]),
            std_f=float(row[5]),
            p10_f=float(row[6]),
            p50_f=float(row[7]),
            p90_f=float(row[8]),
        )
    return chosen


def select_point_in_time_market_mids(
    con: sqlite3.Connection,
    horizon: Horizon,
    *,
    max_target_date: str | None = None,
    max_spread: float = 0.25,
) -> dict[str, float]:
    """Load latest strictly pre-cutoff Kalshi market mid per weather ticker."""
    sql = """
        SELECT ts, ticker, icao, target_date, market_bid, market_ask
        FROM sbe_weather_signals
    """
    params: list[Any] = []
    if max_target_date is not None:
        sql += " WHERE target_date <= ?"
        params.append(max_target_date)
    sql += " ORDER BY ts ASC"

    mids: dict[str, float] = {}
    for row in con.execute(sql, params):
        ts = float(row[0])
        ticker = str(row[1])
        icao = str(row[2])
        target_date = str(row[3])
        bid = row[4]
        ask = row[5]
        if bid is None or ask is None:
            continue
        bid_f, ask_f = float(bid), float(ask)
        if not (0.0 <= bid_f <= ask_f <= 1.0) or (ask_f - bid_f) > max_spread:
            continue
        if ts > cutoff_ts_for_horizon(target_date, icao, horizon):
            continue
        mids[ticker] = 0.5 * (bid_f + ask_f)
    return mids


def select_observed_daily_maxes(
    con: sqlite3.Connection,
    *,
    max_target_date: str | None = None,
) -> dict[tuple[str, str], float]:
    """Load max observed ASOS temperature per `(icao, target_date)` from `sbe_weather_signals`."""
    sql = """
        SELECT icao, target_date, MAX(observed_max_f)
        FROM sbe_weather_signals
        WHERE observed_max_f IS NOT NULL
    """
    params: list[Any] = []
    if max_target_date is not None:
        sql += " AND target_date <= ?"
        params.append(max_target_date)
    sql += " GROUP BY icao, target_date"
    out: dict[tuple[str, str], float] = {}
    for row in con.execute(sql, params):
        if row[2] is not None:
            out[(str(row[0]), str(row[1]))] = float(row[2])
    return out


def _round_half_up(temp_f: float) -> int:
    return math.floor(temp_f + 0.5)


def market_matches_temp(mkt: SettledWeatherMarket, temp_f: float) -> bool:
    """Return True if integer NWS CLI high (half degrees round up) resolves `mkt` to YES."""
    t_int = _round_half_up(float(temp_f))
    if mkt.strike_type == "between" and mkt.floor_strike is not None and mkt.cap_strike is not None:
        return mkt.floor_strike <= t_int <= mkt.cap_strike
    if mkt.strike_type == "greater" and mkt.floor_strike is not None:
        return t_int > mkt.floor_strike
    if mkt.strike_type == "greater_or_equal" and mkt.floor_strike is not None:
        return t_int >= mkt.floor_strike
    if mkt.strike_type == "less" and mkt.cap_strike is not None:
        return t_int < mkt.cap_strike
    if mkt.strike_type == "less_or_equal" and mkt.cap_strike is not None:
        return t_int <= mkt.cap_strike
    return False


def infer_realized_temp_f(
    markets: Sequence[SettledWeatherMarket],
    observed_max_f: float | None = None,
) -> float | None:
    """Infer realized NWS CLI high temp (°F) from finalized Kalshi markets + ASOS observation."""
    winning = [m for m in markets if m.result == "yes"]
    if len(winning) == 1:
        w = winning[0]
        if w.strike_type == "between" and w.floor_strike is not None and w.cap_strike is not None:
            if observed_max_f is not None and (w.floor_strike - 0.5) <= observed_max_f <= (w.cap_strike + 0.5):
                return float(min(max(_round_half_up(observed_max_f), w.floor_strike), w.cap_strike))
            return 0.5 * (float(w.floor_strike) + float(w.cap_strike))
        if observed_max_f is not None and market_matches_temp(w, observed_max_f):
            return float(_round_half_up(observed_max_f))
        if w.strike_type == "greater" and w.floor_strike is not None:
            return float(w.floor_strike) + 1.0
        if w.strike_type == "greater_or_equal" and w.floor_strike is not None:
            return float(w.floor_strike)
        if w.strike_type == "less" and w.cap_strike is not None:
            return float(w.cap_strike) - 1.0
        if w.strike_type == "less_or_equal" and w.cap_strike is not None:
            return float(w.cap_strike)
    if observed_max_f is not None:
        return float(_round_half_up(observed_max_f))
    return None


def build_grand_ensemble_snapshots(
    snapshots: Mapping[tuple[str, str, str], EnsembleSnapshot],
    *,
    min_models: int = 2,
    consensus_max_spread_f: float = 2.0,
) -> tuple[dict[tuple[str, str], EnsembleSnapshot], dict[tuple[str, str], EnsembleSnapshot]]:
    """Pool multi-system members into `grand_ensemble` and cross-system `grand_consensus`."""
    grouped: dict[tuple[str, str], list[EnsembleSnapshot]] = defaultdict(list)
    for (icao, target_date, _model), snap in snapshots.items():
        grouped[(icao, target_date)].append(snap)

    grand: dict[tuple[str, str], EnsembleSnapshot] = {}
    consensus: dict[tuple[str, str], EnsembleSnapshot] = {}
    for (icao, target_date), items in grouped.items():
        if len(items) < min_models:
            continue
        pooled: list[float] = []
        means: list[float] = []
        latest_ts = 0.0
        for s in items:
            pooled.extend(s.members_f)
            means.append(s.mean_f)
            latest_ts = max(latest_ts, s.ts)
        gs = _snapshot_from_members(
            ts=latest_ts,
            icao=icao,
            target_date=target_date,
            model="grand_ensemble",
            members=pooled,
        )
        grand[(icao, target_date)] = gs
        if (max(means) - min(means)) <= consensus_max_spread_f + 1e-9:
            consensus[(icao, target_date)] = _snapshot_from_members(
                ts=latest_ts,
                icao=icao,
                target_date=target_date,
                model="grand_consensus",
                members=pooled,
            )
    return grand, consensus


def evaluate_ensemble_calibration(
    snapshots: Mapping[tuple[str, str, str], EnsembleSnapshot],
    settled_markets: Sequence[SettledWeatherMarket],
    *,
    horizon: Horizon,
    market_mids: Mapping[str, float] | None = None,
    observed_maxes: Mapping[tuple[str, str], float] | None = None,
    kernel_sigma_f: float = 1.0,
    consensus_max_spread_f: float = 2.0,
) -> tuple[list[ModelCalibrationSummary], dict[str, StationCalibration]]:
    """Score per-model & pooled Grand Ensemble accuracy, dispersion, Brier, and station calibration."""
    mids = market_mids or {}
    obs = observed_maxes or {}

    markets_by_cd: dict[tuple[str, str], list[SettledWeatherMarket]] = defaultdict(list)
    for m in settled_markets:
        markets_by_cd[(m.icao, m.target_date)].append(m)

    realized_by_cd: dict[tuple[str, str], float] = {}
    for cd, mkts in markets_by_cd.items():
        val = infer_realized_temp_f(mkts, obs.get(cd))
        if val is not None:
            realized_by_cd[cd] = val

    # Organize snapshots by model name (plus pooled grand_ensemble and grand_consensus)
    by_model: dict[str, dict[tuple[str, str], EnsembleSnapshot]] = defaultdict(dict)
    for (icao, target_date, model), snap in snapshots.items():
        by_model[model][(icao, target_date)] = snap

    grand, consensus = build_grand_ensemble_snapshots(
        snapshots, min_models=2, consensus_max_spread_f=consensus_max_spread_f
    )
    if grand:
        by_model["grand_ensemble"] = grand
    if consensus:
        by_model["grand_consensus"] = consensus

    summaries: list[ModelCalibrationSummary] = []
    model_order = sorted(k for k in by_model if not k.startswith("grand_")) + [
        k for k in ("grand_ensemble", "grand_consensus") if k in by_model
    ]

    for model_name in model_order:
        cd_map = by_model[model_name]
        errs: list[float] = []
        stds: list[float] = []
        in_pi80 = 0
        brier_all: list[float] = []
        brier_mod_m: list[float] = []
        brier_mkt_m: list[float] = []

        for cd, snap in sorted(cd_map.items()):
            actual = realized_by_cd.get(cd)
            if actual is not None:
                err = snap.mean_f - actual
                errs.append(err)
                stds.append(snap.std_f)
                if snap.p10_f - 0.5 <= actual <= snap.p90_f + 0.5:
                    in_pi80 += 1

            for mkt in markets_by_cd.get(cd, ()):
                y = 1.0 if mkt.result == "yes" else 0.0
                p = ensemble_bracket_prob(
                    snap.members_f,
                    mkt.strike_type,
                    mkt.floor_strike,
                    mkt.cap_strike,
                    kernel_sigma_f=kernel_sigma_f,
                )
                bs = (p - y) ** 2
                brier_all.append(bs)
                if mkt.ticker in mids:
                    brier_mod_m.append(bs)
                    brier_mkt_m.append((mids[mkt.ticker] - y) ** 2)

        if not errs and not brier_all:
            continue
        n_cd = len(errs)
        bias_f = sum(errs) / n_cd if n_cd else 0.0
        mae_f = sum(abs(e) for e in errs) / n_cd if n_cd else 0.0
        rmse_f = math.sqrt(sum(e * e for e in errs) / n_cd) if n_cd else 0.0
        mean_std = sum(stds) / n_cd if n_cd else 0.0
        ss_ratio = (mean_std / rmse_f) if rmse_f > 1e-6 else 0.0
        cov80 = (in_pi80 / n_cd) if n_cd else 0.0
        b_all = (sum(brier_all) / len(brier_all)) if brier_all else None
        b_mm = (sum(brier_mod_m) / len(brier_mod_m)) if brier_mod_m else None
        b_mk = (sum(brier_mkt_m) / len(brier_mkt_m)) if brier_mkt_m else None
        b_diff = (b_mm - b_mk) if (b_mm is not None and b_mk is not None) else None

        summaries.append(
            ModelCalibrationSummary(
                model=model_name,
                horizon=horizon,
                city_days=n_cd,
                bias_f=round(bias_f, 3),
                mae_f=round(mae_f, 3),
                rmse_f=round(rmse_f, 3),
                mean_std_f=round(mean_std, 3),
                spread_skill_ratio=round(ss_ratio, 3),
                pi80_coverage=round(cov80, 3),
                markets_scored=len(brier_all),
                brier_model=round(b_all, 5) if b_all is not None else None,
                matched_market_count=len(brier_mod_m),
                brier_model_matched=round(b_mm, 5) if b_mm is not None else None,
                brier_market_matched=round(b_mk, 5) if b_mk is not None else None,
                brier_diff_vs_market=round(b_diff, 5) if b_diff is not None else None,
            )
        )

    # Fit per-station calibration using pooled grand_ensemble (or fallback to best available model)
    station_obs: dict[str, list[tuple[float, Sequence[float]]]] = defaultdict(list)
    station_source = grand if grand else (by_model.get("ecmwf_ifs025") or {})
    for (icao, target_date), snap in sorted(station_source.items()):
        actual = realized_by_cd.get((icao, target_date))
        if actual is not None:
            station_obs[icao].append((actual, snap.members_f))

    station_cals = {
        icao: fit_station_calibration(icao, pairs)
        for icao, pairs in sorted(station_obs.items())
    }
    return summaries, station_cals
