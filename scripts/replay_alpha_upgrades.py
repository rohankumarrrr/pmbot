#!/usr/bin/env python3
"""Offline alpha-upgrade replay study on recorded SBE shadow DB + gzipped SBE tape.

Evaluates four literature-backed upgrades from docs/RESEARCH_LOG.md head-to-head
using exact settled outcomes and event-clustered bootstrap 95% confidence intervals:
  1. Engine 3 (Crypto 5 Hz VRP): near-expiry pin-risk filter + 5 Hz bipower jump-spike audit.
  2. Engine 1 (SBE LIP v2): Bartlett-O'Hara YES/NO optimism-tax split + signed-flow SBE VPIN on tape.
  3. Feil-Nendel (2026) logit-space vs linear binary inventory reservation pricing.
  4. 1D PAVA monotone / Duchi simplex cross-strike consistency on Engine 3 ladders & Engine 4 brackets.
"""

from __future__ import annotations

import argparse
import collections
import glob
import gzip
import json
import math
import random
import re
import sqlite3
from pathlib import Path
from typing import Any

from pmbot.engines.crypto_pricer import TickBuffer, is_pin_risk, pin_risk_zscore
from pmbot.microstructure import (
    SignedFlowVPIN,
    cross_strike_consistency,
    linear_reservation_price,
    logit_reservation_price,
)
from pmbot.web.collectors import fetch_public_markets

POST_QUEUE_AHEAD_TS = 1796460840.0  # 2026-12-05 03:54 EST (matches collectors.py)


def _asset_from_ticker(ticker: str) -> str:
    u = ticker.upper()
    if "BTC" in u:
        return "BTC"
    if "ETH" in u:
        return "ETH"
    if "SOL" in u:
        return "SOL"
    return "OTHER"


def _event_bootstrap_roi(
    rows: list[dict[str, Any]],
    *,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    if not rows:
        return {
            "trades": 0,
            "wins": 0,
            "win_rate": 0.0,
            "events": 0,
            "staked_usd": 0.0,
            "pnl_usd": 0.0,
            "roi_pct": 0.0,
            "ci95_low_pct": 0.0,
            "ci95_high_pct": 0.0,
            "sig_pos": False,
        }
    by_ev: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in rows:
        by_ev[r["event_ticker"]].append(r)
    ev_totals = [
        (sum(x["staked"] for x in grp), sum(x["pnl"] for x in grp))
        for grp in by_ev.values()
    ]
    staked = sum(s for s, _ in ev_totals)
    pnl = sum(p for _, p in ev_totals)
    wins = sum(1 for r in rows if r["won"])
    roi = (100.0 * pnl / staked) if staked > 0 else 0.0
    rng = random.Random(seed)
    k = len(ev_totals)
    boots: list[float] = []
    for _ in range(n_boot):
        bs = 0.0
        bp = 0.0
        for _ in range(k):
            s, p = ev_totals[rng.randrange(k)]
            bs += s
            bp += p
        boots.append((100.0 * bp / bs) if bs > 0 else 0.0)
    boots.sort()
    lo = boots[int(0.025 * n_boot)]
    hi = boots[int(0.975 * n_boot)]
    return {
        "trades": len(rows),
        "wins": wins,
        "win_rate": round(100.0 * wins / len(rows), 1),
        "events": k,
        "staked_usd": round(staked, 2),
        "pnl_usd": round(pnl, 2),
        "roi_pct": round(roi, 2),
        "ci95_low_pct": round(lo, 2),
        "ci95_high_pct": round(hi, 2),
        "sig_pos": lo > 0.0,
    }


def _load_crypto_cohort(
    con: sqlite3.Connection,
    market_meta: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    raw = con.execute(
        """SELECT f.id, f.signal_id, f.ticker, f.event_ticker, f.side, f.price, f.contracts,
                  f.fill_ts, f.spot_at_fill, f.is_counterfactual,
                  s.ts AS sig_ts, s.index_id, s.spot, s.strike, s.tau_sec,
                  s.realized_vol, s.implied_vol, s.fair_prob, s.market_bid, s.market_ask,
                  s.edge, s.delta_cancel_usd
           FROM sbe_crypto_fills f
           JOIN sbe_crypto_signals s ON f.signal_id = s.id
           WHERE f.fill_ts >= ? AND f.is_counterfactual = 0
           ORDER BY f.fill_ts ASC""",
        [POST_QUEUE_AHEAD_TS],
    ).fetchall()

    # Strict 1-per-ticker deduplication (first settled fill per ticker, matching collectors.py)
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for r in raw:
        t = r["ticker"]
        if t in seen:
            continue
        meta = market_meta.get(t) or {}
        res = meta.get("result")
        if res not in ("yes", "no"):
            continue
        seen.add(t)
        side = r["side"]
        price = float(r["price"])
        contracts = float(r["contracts"])
        staked = price * contracts
        won = side == res
        pnl = (contracts - staked) if won else -staked
        # Elapsed time from signal placement to fill, so tau_at_fill is exact
        tau_at_fill = max(0.0, float(r["tau_sec"]) - max(0.0, float(r["fill_ts"]) - float(r["sig_ts"])))
        spot_used = float(r["spot_at_fill"] or r["spot"])
        rvol = float(r["realized_vol"] or 0.0)
        z_place = pin_risk_zscore(float(r["spot"]), float(r["strike"]), float(r["tau_sec"]), rvol)
        z_fill = pin_risk_zscore(spot_used, float(r["strike"]), tau_at_fill, rvol)
        rows.append(
            {
                "ticker": t,
                "event_ticker": r["event_ticker"],
                "asset": _asset_from_ticker(t),
                "index_id": r["index_id"],
                "side": side,
                "price": price,
                "contracts": contracts,
                "staked": staked,
                "won": won,
                "pnl": pnl,
                "sig_ts": float(r["sig_ts"]),
                "fill_ts": float(r["fill_ts"]),
                "spot": float(r["spot"]),
                "spot_at_fill": spot_used,
                "strike": float(r["strike"]),
                "tau_sec": float(r["tau_sec"]),
                "tau_at_fill": tau_at_fill,
                "rvol": rvol,
                "ivol": float(r["implied_vol"] or 0.0),
                "iv_rv_gap": float(r["implied_vol"] or 0.0) - rvol,
                "edge": float(r["edge"]),
                "delta_cancel_usd": float(r["delta_cancel_usd"]),
                "z_place": z_place,
                "z_fill": z_fill,
            }
        )
    return rows


def analyze_engine3_filters(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "baseline_all": _event_bootstrap_roi(rows),
        "baseline_by_asset": {
            a: _event_bootstrap_roi([r for r in rows if r["asset"] == a])
            for a in ("BTC", "ETH", "SOL")
        },
    }

    # Diagnostic breakdown by tau_at_fill and |z_place|
    tau_buckets = [
        ("tau<15m", lambda r: r["tau_at_fill"] < 900),
        ("15m-30m", lambda r: 900 <= r["tau_at_fill"] < 1800),
        ("30m-60m", lambda r: 1800 <= r["tau_at_fill"] < 3600),
        ("tau>=60m", lambda r: r["tau_at_fill"] >= 3600),
    ]
    out["by_tau_bucket"] = {
        name: {
            "all": _event_bootstrap_roi([r for r in rows if fn(r)]),
            "BTC": _event_bootstrap_roi([r for r in rows if r["asset"] == "BTC" and fn(r)]),
            "ETH": _event_bootstrap_roi([r for r in rows if r["asset"] == "ETH" and fn(r)]),
        }
        for name, fn in tau_buckets
    }

    # Diagnostic breakdown by realized vol regime
    rv_buckets = [
        ("rv<0.50", lambda r: r["rvol"] < 0.50),
        ("0.50<=rv<0.80", lambda r: 0.50 <= r["rvol"] < 0.80),
        ("0.80<=rv<1.10", lambda r: 0.80 <= r["rvol"] < 1.10),
        ("rv>=1.10", lambda r: r["rvol"] >= 1.10),
    ]
    out["by_rvol_bucket"] = {
        name: {
            "all": _event_bootstrap_roi([r for r in rows if fn(r)]),
            "BTC": _event_bootstrap_roi([r for r in rows if r["asset"] == "BTC" and fn(r)]),
            "ETH": _event_bootstrap_roi([r for r in rows if r["asset"] == "ETH" and fn(r)]),
        }
        for name, fn in rv_buckets
    }

    # Pin-risk filter sweep (using placement-time spot & tau — zero lookahead!)
    pin_grid = []
    for max_tau in (600.0, 900.0, 1200.0, 1800.0):
        for max_z in (1.0, 1.25, 1.5, 2.0):
            kept = [
                r
                for r in rows
                if not is_pin_risk(r["spot"], r["strike"], r["tau_sec"], r["rvol"], max_tau_sec=max_tau, max_abs_z=max_z)
            ]
            dropped = len(rows) - len(kept)
            pin_grid.append(
                {
                    "max_tau_sec": int(max_tau),
                    "max_abs_z": max_z,
                    "dropped": dropped,
                    "all": _event_bootstrap_roi(kept),
                    "BTC": _event_bootstrap_roi([r for r in kept if r["asset"] == "BTC"]),
                    "ETH": _event_bootstrap_roi([r for r in kept if r["asset"] == "ETH"]),
                    "SOL": _event_bootstrap_roi([r for r in kept if r["asset"] == "SOL"]),
                }
            )
    out["pin_risk_sweep"] = pin_grid

    # Also test entry price floor / ceiling & edge hurdle on BTC vs ETH
    price_grid = []
    for min_p, max_p in ((0.50, 0.90), (0.60, 0.90), (0.65, 0.90), (0.70, 0.90), (0.15, 0.85)):
        kept = [r for r in rows if min_p <= r["price"] <= max_p]
        price_grid.append(
            {
                "price_band": f"[{min_p:.2f},{max_p:.2f}]",
                "all": _event_bootstrap_roi(kept),
                "BTC": _event_bootstrap_roi([r for r in kept if r["asset"] == "BTC"]),
                "ETH": _event_bootstrap_roi([r for r in kept if r["asset"] == "ETH"]),
            }
        )
    out["price_band_sweep"] = price_grid
    return out


def analyze_tape_jump_and_vpin(
    tape_dir: Path,
    crypto_rows: list[dict[str, Any]],
    lp_fill_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    files = sorted(glob.glob(str(tape_dir / "prod_sbe_*.jsonl.gz")))
    if not files:
        return {"tape_files": 0}

    # Index crypto fills that occurred inside the tape's time window
    # Fast scan of first & last timestamp from filename or lines
    cf_buffers: dict[str, TickBuffer] = {
        idx: TickBuffer(index_id=idx, window_sec=1200.0)  # type: ignore[arg-type]
        for idx in ("BRTI", "ETHUSD_RTI", "SOLUSD_RTI")
    }
    vpin_trackers: dict[str, SignedFlowVPIN] = {}
    trade_counts = 0
    cf_counts = 0
    msg_types: collections.Counter[str] = collections.Counter()

    # Map fills by index_id sorted by sig_ts so we snapshot jump_stats right at sig_ts (no lookahead!)
    fills_by_idx: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in sorted(crypto_rows, key=lambda x: x["sig_ts"]):
        fills_by_idx[r["index_id"]].append(r)
    fill_cursors: dict[str, int] = {k: 0 for k in fills_by_idx}
    crypto_jump_snapshots: list[dict[str, Any]] = []

    # Map LP fills by ticker sorted by fill_ts to capture VPIN right before fill
    lp_by_ticker: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for lf in sorted(lp_fill_rows, key=lambda x: float(x["fill_ts"])):
        lp_by_ticker[lf["ticker"]].append(lf)
    lp_cursors: dict[str, int] = {k: 0 for k in lp_by_ticker}
    lp_vpin_snapshots: list[dict[str, Any]] = []

    first_ts: float | None = None
    last_ts: float | None = None
    toxic_triggers = 0
    vpin_samples: list[float] = []

    for fpath in files:
        try:
            with gzip.open(fpath, "rt", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if not line:
                        continue
                    # Fast string pre-filter: skip high-volume RfqCreatedEvent JSON parsing!
                    if '"RfqCreatedEvent"' in line:
                        msg_types["RfqCreatedEvent"] += 1
                        continue
                    if '"OrderbookDelta"' in line:
                        msg_types["OrderbookDelta"] += 1
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    tname = ev.get("type") or "unknown"
                    msg_types[tname] += 1
                    ts_ms = ev.get("recv_ts_ms")
                    ts = (ts_ms / 1000.0) if ts_ms else 0.0
                    if ts > 0:
                        if first_ts is None:
                            first_ts = ts
                        last_ts = ts
                    data = ev.get("data") or {}

                    if tname == "CfBenchmarks5HzEvent":
                        idx = data.get("index_id")
                        val = data.get("value_usd")
                        if idx in cf_buffers and val and val > 0:
                            cf_counts += 1
                            # Advance any crypto fills whose sig_ts <= ts BEFORE pushing this tick (no lookahead!)
                            flist = fills_by_idx.get(idx)
                            if flist:
                                c = fill_cursors[idx]
                                while c < len(flist) and flist[c]["sig_ts"] < (first_ts or 0.0):
                                    c += 1
                                while c < len(flist) and flist[c]["sig_ts"] <= ts:
                                    js = cf_buffers[idx].jump_stats(short_sec=30.0, long_sec=900.0)
                                    if js is not None:
                                        crypto_jump_snapshots.append(
                                            {
                                                "ticker": flist[c]["ticker"],
                                                "asset": flist[c]["asset"],
                                                "won": flist[c]["won"],
                                                "pnl": flist[c]["pnl"],
                                                "staked": flist[c]["staked"],
                                                "rv_ratio": js.rv_ratio,
                                                "jump_share": js.jump_share,
                                                "max_abs_ret": js.max_abs_log_ret,
                                            }
                                        )
                                    c += 1
                                fill_cursors[idx] = c
                            cf_buffers[idx].push(ts, float(val))

                    elif tname in ("Trade", "TradeEvent", "PublicTrade"):
                        ticker = data.get("market_ticker") or data.get("ticker")
                        taker_side = (data.get("taker_side") or "").lower()
                        sz = float(data.get("count") or data.get("size") or data.get("contracts") or 0.0)
                        if ticker and taker_side in ("yes", "no") and sz > 0:
                            trade_counts += 1
                            tr = vpin_trackers.get(ticker)
                            if tr is None:
                                tr = SignedFlowVPIN(bucket_volume=50.0, window_buckets=8)
                                vpin_trackers[ticker] = tr
                            # Snapshot VPIN right BEFORE any LP fill at this timestamp
                            llist = lp_by_ticker.get(ticker)
                            if llist:
                                c = lp_cursors[ticker]
                                while c < len(llist) and float(llist[c]["fill_ts"]) < (first_ts or 0.0):
                                    c += 1
                                while c < len(llist) and float(llist[c]["fill_ts"]) <= ts:
                                    lp_vpin_snapshots.append(
                                        {
                                            "ticker": ticker,
                                            "side": llist[c]["side"],
                                            "is_cf": int(llist[c]["is_counterfactual"]),
                                            "vpin": tr.vpin,
                                            "signed_imb": tr.signed_imbalance,
                                            "buckets": tr.completed_buckets,
                                            "toxic": tr.toxic_for_side(llist[c]["side"], vpin_threshold=0.70, min_buckets=4),
                                        }
                                    )
                                    c += 1
                                lp_cursors[ticker] = c
                            prev_b = tr.completed_buckets
                            v = tr.update(taker_side, sz)  # type: ignore[arg-type]
                            if v is not None and tr.completed_buckets > prev_b:
                                vpin_samples.append(v)
                                if tr.ready and v >= 0.70:
                                    toxic_triggers += 1
        except (EOFError, OSError):
            # Active chunk being written by pmbot-sbe-shadow or rotated chunk without EOF trailer
            continue

    # Summarize jump snapshots (wins vs losses)
    jump_summary: dict[str, Any] = {"matched_fills": len(crypto_jump_snapshots)}
    if crypto_jump_snapshots:
        wins = [x for x in crypto_jump_snapshots if x["won"]]
        losses = [x for x in crypto_jump_snapshots if not x["won"]]
        def _avg(lst: list[dict[str, Any]], key: str) -> float | None:
            vals = [x[key] for x in lst if x[key] is not None]
            return round(sum(vals) / len(vals), 4) if vals else None
        jump_summary["wins_avg_rv_ratio"] = _avg(wins, "rv_ratio")
        jump_summary["losses_avg_rv_ratio"] = _avg(losses, "rv_ratio")
        jump_summary["wins_avg_jump_share"] = _avg(wins, "jump_share")
        jump_summary["losses_avg_jump_share"] = _avg(losses, "jump_share")
        # Threshold test: drop fills when rv_ratio > 1.75 or jump_share > 0.45
        kept_j = [
            x
            for x in crypto_jump_snapshots
            if not ((x["rv_ratio"] or 0.0) > 1.75 or x["jump_share"] > 0.45)
        ]
        tot_s = sum(x["staked"] for x in crypto_jump_snapshots)
        tot_p = sum(x["pnl"] for x in crypto_jump_snapshots)
        ks = sum(x["staked"] for x in kept_j)
        kp = sum(x["pnl"] for x in kept_j)
        jump_summary["tape_window_baseline_roi_pct"] = round(100.0 * tot_p / tot_s, 2) if tot_s else 0.0
        jump_summary["tape_window_filtered_trades"] = len(kept_j)
        jump_summary["tape_window_filtered_roi_pct"] = round(100.0 * kp / ks, 2) if ks else 0.0

    vpin_summary = {
        "trades_replayed": trade_counts,
        "tickers_with_trades": len(vpin_trackers),
        "tickers_ready_8x50": sum(1 for t in vpin_trackers.values() if t.ready),
        "bucket_completions": len(vpin_samples),
        "mean_vpin": round(sum(vpin_samples) / len(vpin_samples), 3) if vpin_samples else None,
        "p90_vpin": round(sorted(vpin_samples)[int(0.9 * len(vpin_samples))], 3) if vpin_samples else None,
        "toxic_bucket_triggers_ge_070": toxic_triggers,
        "lp_fills_in_tape_window": lp_vpin_snapshots,
    }

    return {
        "tape_files": len(files),
        "tape_span_hours": round(((last_ts - first_ts) / 3600.0), 2) if (first_ts and last_ts) else 0.0,
        "msg_type_counts": dict(msg_types.most_common(10)),
        "cf_ticks_replayed": cf_counts,
        "crypto_jump_audit": jump_summary,
        "vpin_audit": vpin_summary,
    }


def analyze_engine1_optimism_tax_and_logit(
    lp_fills: list[dict[str, Any]],
    market_meta: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    real = [f for f in lp_fills if int(f["is_counterfactual"]) == 0]
    by_side: dict[str, dict[str, float]] = {
        "yes": {"fills": 0, "notional": 0.0, "mtm": 0.0, "contracts": 0.0},
        "no": {"fills": 0, "notional": 0.0, "mtm": 0.0, "contracts": 0.0},
    }
    logit_vs_linear_diffs: list[dict[str, Any]] = []

    for f in real:
        side = f["side"]
        price = float(f["price"])
        qty = float(f["contracts"])
        meta = market_meta.get(f["ticker"]) or {}
        res = meta.get("result")
        if res in ("yes", "no"):
            mark_side = 1.0 if res == side else 0.0
        elif meta.get("yes_bid") is not None and meta.get("yes_ask") is not None:
            mid = 0.5 * (meta["yes_bid"] + meta["yes_ask"])
            mark_side = mid if side == "yes" else (1.0 - mid)
        elif f.get("mid_at_fill") is not None:
            mid = float(f["mid_at_fill"])
            mark_side = mid if side == "yes" else (1.0 - mid)
        else:
            mark_side = price
        mtm = (mark_side - price) * qty
        s = by_side[side]
        s["fills"] += 1
        s["notional"] += price * qty
        s["mtm"] += mtm
        s["contracts"] += qty

        # Compare Feil-Nendel logit vs linear reservation skew after taking `qty` contracts
        mid_yes = float(f["mid_at_fill"] or (price if side == "yes" else 1.0 - price))
        net_q = qty if side == "yes" else -qty
        # Match mid-probability slope at p=0.5: gamma_logit = 4 * gamma_linear
        gamma_lin = 0.0005  # 5 cents per 100 contracts at p=0.50
        gamma_logit = 4.0 * gamma_lin
        r_lin = linear_reservation_price(mid_yes, net_q, gamma_linear=gamma_lin)
        r_log = logit_reservation_price(mid_yes, net_q, gamma=gamma_logit)
        shift_lin = abs(r_lin - mid_yes)
        shift_log = abs(r_log - mid_yes)
        logit_vs_linear_diffs.append(
            {
                "ticker": f["ticker"],
                "mid_yes": round(mid_yes, 3),
                "is_tail": mid_yes < 0.25 or mid_yes > 0.75,
                "shift_linear": shift_lin,
                "shift_logit": shift_log,
                "boundary_compression_ratio": (shift_log / shift_lin) if shift_lin > 1e-9 else 1.0,
            }
        )

    for s in by_side.values():
        s["notional"] = round(s["notional"], 2)
        s["mtm"] = round(s["mtm"], 2)
        s["mtm_pct"] = round(100.0 * s["mtm"] / s["notional"], 2) if s["notional"] > 0 else 0.0

    tail_items = [x for x in logit_vs_linear_diffs if x["is_tail"]]
    mid_items = [x for x in logit_vs_linear_diffs if not x["is_tail"]]
    return {
        "engine1_real_fills_by_side": by_side,
        "feil_nendel_logit_vs_linear": {
            "total_fills_evaluated": len(logit_vs_linear_diffs),
            "tail_fills_count": len(tail_items),
            "tail_avg_linear_shift_cents": round(100.0 * sum(x["shift_linear"] for x in tail_items) / len(tail_items), 2) if tail_items else 0.0,
            "tail_avg_logit_shift_cents": round(100.0 * sum(x["shift_logit"] for x in tail_items) / len(tail_items), 2) if tail_items else 0.0,
            "mid_fills_count": len(mid_items),
            "mid_avg_linear_shift_cents": round(100.0 * sum(x["shift_linear"] for x in mid_items) / len(mid_items), 2) if mid_items else 0.0,
            "mid_avg_logit_shift_cents": round(100.0 * sum(x["shift_logit"] for x in mid_items) / len(mid_items), 2) if mid_items else 0.0,
        },
    }


def analyze_cross_strike_consistency(con: sqlite3.Connection) -> dict[str, Any]:
    # 1. Engine 3 crypto threshold ladders (monotone decreasing in strike)
    c_rows = con.execute(
        """SELECT event_ticker, CAST(ts / 60 AS INTEGER) AS minute_bucket, strike,
                  AVG(0.5 * (market_bid + market_ask)) AS mid
           FROM sbe_crypto_signals
           WHERE ts >= ? AND market_bid > 0 AND market_ask > market_bid
           GROUP BY event_ticker, minute_bucket, strike""",
        [POST_QUEUE_AHEAD_TS],
    ).fetchall()
    ladders: dict[tuple[str, int], list[tuple[float, float]]] = collections.defaultdict(list)
    for r in c_rows:
        ladders[(r["event_ticker"], int(r["minute_bucket"]))].append((float(r["strike"]), float(r["mid"])))

    crypto_snaps = 0
    crypto_viol_ge_1c = 0
    crypto_max_viol = 0.0
    for pts in ladders.values():
        if len(pts) < 3:
            continue
        pts.sort(key=lambda x: x[0])
        c = cross_strike_consistency([m for _, m in pts], mode="decreasing")
        crypto_snaps += 1
        if c.max_abs_violation >= 0.01:
            crypto_viol_ge_1c += 1
        crypto_max_viol = max(crypto_max_viol, c.max_abs_violation)

    # 2. Engine 4 weather mutually exclusive partitions (simplex sum = 1)
    # Use latest snapshot per (event_ticker, ticker) for each event with >= 5 brackets
    w_rows = con.execute(
        """SELECT event_ticker, ticker,
                  0.5 * (market_bid + market_ask) AS mid,
                  fair_prob
           FROM sbe_weather_signals
           WHERE id IN (SELECT MAX(id) FROM sbe_weather_signals GROUP BY ticker)
             AND market_ask > 0"""
    ).fetchall()
    w_events: dict[str, list[tuple[str, float, float]]] = collections.defaultdict(list)
    for r in w_rows:
        w_events[r["event_ticker"]].append((r["ticker"], float(r["mid"]), float(r["fair_prob"])))

    w_checked = 0
    w_sum_devs: list[float] = []
    w_viol_ge_5c = 0
    w_max_sum_dev = 0.0
    for ev, items in w_events.items():
        if len(items) < 5:
            continue
        mids = [m for _, m, _ in items]
        c = cross_strike_consistency(mids, mode="simplex")
        dev = abs(c.raw_sum - 1.0)
        w_checked += 1
        w_sum_devs.append(dev)
        if dev >= 0.05:
            w_viol_ge_5c += 1
        w_max_sum_dev = max(w_max_sum_dev, dev)

    return {
        "crypto_threshold_ladders": {
            "snapshots_ge_3_strikes": crypto_snaps,
            "monotonicity_violations_ge_1c": crypto_viol_ge_1c,
            "max_abs_violation": round(crypto_max_viol, 4),
        },
        "weather_bracket_partitions": {
            "events_ge_5_brackets": w_checked,
            "mean_abs_simplex_sum_dev": round(sum(w_sum_devs) / len(w_sum_devs), 4) if w_sum_devs else 0.0,
            "events_sum_dev_ge_5c": w_viol_ge_5c,
            "max_simplex_sum_dev": round(w_max_sum_dev, 4),
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Run offline alpha-upgrade replay study on SBE shadow DB + tape")
    ap.add_argument("--db", default="data/sbe_shadow.sqlite")
    ap.add_argument("--tape-dir", default="data/tape")
    ap.add_argument("--skip-tape", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        lp_fills = [dict(r) for r in con.execute("SELECT * FROM sbe_lp_fills ORDER BY fill_ts ASC").fetchall()]
        crypto_tickers = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT ticker FROM sbe_crypto_fills WHERE fill_ts >= ? AND is_counterfactual = 0",
                [POST_QUEUE_AHEAD_TS],
            ).fetchall()
        ]
        all_tickers = sorted({f["ticker"] for f in lp_fills} | set(crypto_tickers))
        market_meta = fetch_public_markets(all_tickers)

        crypto_rows = _load_crypto_cohort(con, market_meta)
        report: dict[str, Any] = {
            "engine3_crypto_analysis": analyze_engine3_filters(crypto_rows),
            "engine1_optimism_and_logit": analyze_engine1_optimism_tax_and_logit(lp_fills, market_meta),
            "cross_strike_consistency": analyze_cross_strike_consistency(con),
        }
        if not args.skip_tape:
            report["tape_replay"] = analyze_tape_jump_and_vpin(Path(args.tape_dir), crypto_rows, lp_fills)
        print(json.dumps(report, indent=2))
    finally:
        con.close()


if __name__ == "__main__":
    main()
