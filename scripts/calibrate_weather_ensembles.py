#!/usr/bin/env python3
"""Read-only calibration report for stored multi-system weather ensembles vs settled Kalshi markets."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from pmbot.engines.weather_calibration import (
    Horizon,
    SettledWeatherMarket,
    evaluate_ensemble_calibration,
    select_observed_daily_maxes,
    select_point_in_time_ensembles,
    select_point_in_time_market_mids,
)
from pmbot.kalshi.client import KalshiClient, KalshiError


def _fetch_event_markets(client: KalshiClient, event_ticker: str) -> list[dict[str, Any]] | None:
    failed = False
    for path in ("/markets", "/historical/markets"):
        try:
            markets = client.get(path, event_ticker=event_ticker, limit=100).get("markets") or []
        except (KalshiError, httpx.HTTPError, ValueError):
            failed = True
            continue
        if markets:
            return markets
    return None if failed else []


def _load_or_fetch_settled_markets(
    con: sqlite3.Connection,
    cache_path: Path,
    *,
    max_target_date: str,
    refresh: bool = False,
    client: KalshiClient,
) -> tuple[list[SettledWeatherMarket], list[str]]:
    cache: dict[str, list[dict[str, Any]]] = {}
    if cache_path.exists() and not refresh:
        try:
            cache = json.loads(cache_path.read_text())
        except Exception:
            cache = {}

    min_row = con.execute("SELECT MIN(target_date) FROM sbe_weather_ensembles").fetchone()
    min_ens_date = str(min_row[0]) if (min_row and min_row[0]) else "0000-01-01"

    ev_rows = con.execute(
        """SELECT DISTINCT event_ticker, icao, target_date
           FROM sbe_weather_signals
           WHERE target_date >= ? AND target_date <= ?
           ORDER BY target_date ASC, event_ticker ASC""",
        (min_ens_date, max_target_date),
    ).fetchall()

    dirty = False
    out: list[SettledWeatherMarket] = []
    not_fetched: list[str] = []
    for event_ticker, icao, target_date in ev_rows:
        et = str(event_ticker)
        raw_mkts = cache.get(et)
        if raw_mkts is None:
            raw_mkts = _fetch_event_markets(client, et)
            if raw_mkts is None:
                not_fetched.append(et)
            if raw_mkts and all(m.get("result") in ("yes", "no") for m in raw_mkts):
                cache[et] = [
                    {
                        "ticker": m.get("ticker"),
                        "strike_type": m.get("strike_type"),
                        "floor_strike": m.get("floor_strike"),
                        "cap_strike": m.get("cap_strike"),
                        "result": m.get("result"),
                    }
                    for m in raw_mkts
                ]
                dirty = True

        for m in raw_mkts or []:
            res = m.get("result")
            st = m.get("strike_type")
            if res not in ("yes", "no") or not st:
                continue
            out.append(
                SettledWeatherMarket(
                    ticker=str(m["ticker"]),
                    event_ticker=et,
                    icao=str(icao),
                    target_date=str(target_date),
                    strike_type=str(st),
                    floor_strike=float(m["floor_strike"]) if m.get("floor_strike") is not None else None,
                    cap_strike=float(m["cap_strike"]) if m.get("cap_strike") is not None else None,
                    result=res,
                )
            )

    if dirty:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True))
    return out, not_fetched


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate stored weather ensembles vs settled Kalshi markets")
    parser.add_argument("--db", default="data/sbe_shadow.sqlite", help="Path to sbe_shadow SQLite database")
    parser.add_argument("--cache", default="data/weather_settlement_cache.json", help="Local settled-market cache")
    parser.add_argument(
        "--max-date",
        default=(dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat(),
        help="Latest settled target_date (YYYY-MM-DD)",
    )
    parser.add_argument("--refresh", action="store_true", help="Ignore local cache and refetch Kalshi results")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        settled, not_fetched = _load_or_fetch_settled_markets(
            con, Path(args.cache), max_target_date=args.max_date, refresh=args.refresh,
            client=KalshiClient(timeout=10.0, max_retries=4, max_rps=5.0),
        )
        obs = select_observed_daily_maxes(con, max_target_date=args.max_date)

        report: dict[str, Any] = {
            "max_date": args.max_date,
            "settled_markets": len(settled),
            "events_not_fetched": not_fetched,
            "horizons": {},
        }
        horizons: tuple[Horizon, ...] = ("day_ahead", "morning", "midday")
        for h in horizons:
            snaps = select_point_in_time_ensembles(con, h, max_target_date=args.max_date)
            mids = select_point_in_time_market_mids(con, h, max_target_date=args.max_date)
            summaries, station_cals = evaluate_ensemble_calibration(
                snaps, settled, horizon=h, market_mids=mids, observed_maxes=obs
            )
            report["horizons"][h] = {
                "models": [
                    {
                        "model": s.model,
                        "city_days": s.city_days,
                        "bias_f": s.bias_f,
                        "mae_f": s.mae_f,
                        "rmse_f": s.rmse_f,
                        "mean_std_f": s.mean_std_f,
                        "spread_skill_ratio": s.spread_skill_ratio,
                        "pi80_coverage": s.pi80_coverage,
                        "markets_scored": s.markets_scored,
                        "brier_model": s.brier_model,
                        "matched_markets": s.matched_market_count,
                        "brier_model_matched": s.brier_model_matched,
                        "brier_market_matched": s.brier_market_matched,
                        "brier_diff_vs_market": s.brier_diff_vs_market,
                    }
                    for s in summaries
                ],
                "stations": {
                    icao: {
                        "samples": c.samples,
                        "bias_f": c.bias_f,
                        "spread_scale": c.spread_scale,
                        "mae_f": c.mae_f,
                    }
                    for icao, c in station_cals.items()
                },
            }

        if args.json:
            print(json.dumps(report, indent=2))
            return

        print(f"Weather Ensemble Calibration Report (through {args.max_date}, {len(settled)} settled markets)")
        if not_fetched:
            print(f"INCOMPLETE: {len(not_fetched)} events could not be downloaded and are left out. "
                  f"Run again to fetch them: {', '.join(not_fetched)}")
        for h in horizons:
            print(f"\n=== HORIZON: {h} ===")
            rows = report["horizons"][h]["models"]
            if not rows:
                print("  (no matched snapshots)")
                continue
            print(
                f"{'model':18s} {'cd':>3s} {'biasF':>7s} {'maeF':>6s} {'rmseF':>6s} {'stdF':>6s} "
                f"{'ssRat':>6s} {'cov80':>6s} {'brierM':>8s} {'brierK':>8s} {'diff':>8s} {'nMkt':>5s}"
            )
            for r in rows:
                bm = f"{r['brier_model_matched']:.5f}" if r["brier_model_matched"] is not None else "    -   "
                bk = f"{r['brier_market_matched']:.5f}" if r["brier_market_matched"] is not None else "    -   "
                df = f"{r['brier_diff_vs_market']:+.5f}" if r["brier_diff_vs_market"] is not None else "    -   "
                print(
                    f"{r['model']:18s} {r['city_days']:3d} {r['bias_f']:+7.2f} {r['mae_f']:6.2f} {r['rmse_f']:6.2f} "
                    f"{r['mean_std_f']:6.2f} {r['spread_skill_ratio']:6.2f} {r['pi80_coverage']:6.2f} "
                    f"{bm:>8s} {bk:>8s} {df:>8s} {r['matched_markets']:5d}"
                )
    finally:
        con.close()


if __name__ == "__main__":
    main()
