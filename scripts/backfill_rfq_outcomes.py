from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import statistics
import time
from pathlib import Path
from typing import Any

from pmbot.engines import rfq_pricer
from pmbot.kalshi.client import KalshiError
from pmbot.sbe_shadow import DEFAULT_PROD_KEY_DIR, DEFAULT_SHADOW_DB, SCHEMA_SQL, load_prod_readonly_client

POST_DEPTH_GUARD_TS = 1797385741.0
POST_SAME_WINDOW_TS = 1797411330.0
TARGET_SIX_IDS = (
    "49aa7607-7b0e-4610-afd0-88a00b2e2622",
    "6c777931-732b-47ed-863c-bb59de3e07c5",
    "608d344f-83c3-4fec-a529-b0ebf7375d5f",
    "db7b53b2-d445-479e-a92c-3076387a654c",
    "64862c4c-70ae-49c5-914f-76e006834d76",
    "d5d1b362-80aa-4e16-881c-69a571a4c3cf",
)


def _has_shared_15m_window(legs_json: str) -> bool:
    seen: set[str] = set()
    for leg in json.loads(legs_json):
        wk = rfq_pricer.extract_window_key(str(leg.get("event") or ""))
        if wk is not None:
            if wk in seen:
                return True
            seen.add(wk)
    return False


def _summarize_bucket(rows: list[sqlite3.Row]) -> dict[str, Any]:
    counts: collections.Counter[str] = collections.Counter(str(r["status"]) for r in rows)
    traded = [r for r in rows if r["status"] == "traded"]
    wins = sum(1 for r in traded if r["would_win"] == rfq_pricer.RFQ_OUTCOME_WIN)
    ties = sum(1 for r in traded if r["would_win"] == rfq_pricer.RFQ_OUTCOME_TIE)
    losses = sum(1 for r in traded if r["would_win"] == rfq_pricer.RFQ_OUTCOME_LOSS)
    winner_margins = [float(r["winner_margin"]) * 100.0 for r in traded if r["winner_margin"] is not None]
    our_margins = [float(r["our_margin"]) * 100.0 for r in traded if r["our_margin"] is not None]
    gaps = [float(r["gap"]) * 100.0 for r in traded if r["gap"] is not None]
    return {
        "total": len(rows),
        "traded": len(traded),
        "no_trade": counts["no_trade"],
        "ambiguous": counts["ambiguous"],
        "error": counts["error"],
        "would_win": wins,
        "ties": ties,
        "would_lose": losses,
        "median_winner_margin_cents": round(statistics.median(winner_margins), 2) if winner_margins else None,
        "median_our_margin_cents": round(statistics.median(our_margins), 2) if our_margins else None,
        "median_gap_cents": round(statistics.median(gaps), 2) if gaps else None,
    }


def build_report(db_path: str | Path, min_ts: float = POST_DEPTH_GUARD_TS) -> dict[str, Any]:
    con = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT o.*, s.legs_json
           FROM sbe_rfq_outcomes o
           JOIN sbe_rfq_signals s ON s.rfq_id = o.rfq_id
           WHERE o.rfq_ts >= ?
           ORDER BY o.rfq_ts ASC""",
        [min_ts],
    ).fetchall()
    before_91 = [r for r in rows if float(r["rfq_ts"]) < POST_SAME_WINDOW_TS]
    after_91 = [r for r in rows if float(r["rfq_ts"]) >= POST_SAME_WINDOW_TS]
    shared_15m = [r for r in rows if _has_shared_15m_window(str(r["legs_json"]))]
    non_shared_before_91 = [r for r in before_91 if not _has_shared_15m_window(str(r["legs_json"]))]
    six_rows = {}
    for rid in TARGET_SIX_IDS:
        r = con.execute("SELECT * FROM sbe_rfq_outcomes WHERE rfq_id = ?", [rid]).fetchone()
        six_rows[rid] = (
            {
                "status": r["status"],
                "trade_count": r["trade_count"],
                "contracts": r["contracts"],
                "taker_outcome_side": r["taker_outcome_side"],
                "maker_price": r["maker_price"],
                "our_bid": r["our_bid"],
                "would_win": r["would_win"],
                "gap": r["gap"],
                "winner_margin": r["winner_margin"],
                "our_margin": r["our_margin"],
            }
            if r is not None
            else None
        )
    con.close()
    return {
        "before_91a0b32": _summarize_bucket(before_91),
        "after_91a0b32": _summarize_bucket(after_91),
        "shared_15m_window": _summarize_bucket(shared_15m),
        "before_91a0b32_non_15m": _summarize_bucket(non_shared_before_91),
        "target_six": six_rows,
    }


def backfill_outcomes(
    db_path: str | Path = DEFAULT_SHADOW_DB,
    key_dir: str | Path = DEFAULT_PROD_KEY_DIR,
    *,
    min_ts: float = POST_DEPTH_GUARD_TS,
    max_rps: float = 2.0,
    fallback_duration_s: float = 120.0,
    retry_errors: bool = True,
) -> dict[str, Any]:
    con = sqlite3.connect(db_path, timeout=90.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=90000;")
    con.executescript(SCHEMA_SQL)
    con.commit()

    exclude_clause = (
        "SELECT rfq_id FROM sbe_rfq_outcomes WHERE status != 'error'"
        if retry_errors
        else "SELECT rfq_id FROM sbe_rfq_outcomes"
    )
    pending_rows = con.execute(
        f"""SELECT rfq_id, ts, deleted_ts, market_ticker, p_mid, yes_bid, no_bid
            FROM sbe_rfq_signals
            WHERE ts >= ? AND should_quote = 1
              AND rfq_id NOT IN ({exclude_clause})
            ORDER BY ts ASC""",
        [min_ts],
    ).fetchall()

    by_market: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
    for row in pending_rows:
        by_market[str(row["market_ticker"])].append(row)

    overlap_windows: dict[str, list[tuple[str, float, float]]] = collections.defaultdict(list)
    if by_market:
        all_rows = con.execute(
            """SELECT rfq_id, market_ticker, ts, deleted_ts
               FROM sbe_rfq_signals
               WHERE should_quote = 1 AND ts >= ?""",
            [min_ts - fallback_duration_s - 10.0],
        ).fetchall()
        for r in all_rows:
            mt = str(r["market_ticker"])
            if mt in by_market:
                r_ts = float(r["ts"])
                r_end = float(r["deleted_ts"]) if r["deleted_ts"] is not None else r_ts + fallback_duration_s
                overlap_windows[mt].append((str(r["rfq_id"]), r_ts, r_end))

    client = load_prod_readonly_client(key_dir)
    min_interval = 1.0 / max(max_rps, 0.1)
    last_call = 0.0
    backoff_s = 0.0
    http_calls = 0
    rate_limits = 0
    pending_writes: list[list[Any]] = []

    def flush_writes() -> None:
        if not pending_writes:
            return
        con.executemany(
            """INSERT OR REPLACE INTO sbe_rfq_outcomes
               (rfq_id, market_ticker, rfq_ts, deleted_ts, checked_ts, status,
                trade_count, contracts, taker_outcome_side, maker_price, our_bid,
                would_win, gap, winner_margin, our_margin, error_detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            pending_writes,
        )
        con.commit()
        pending_writes.clear()

    markets = list(by_market.items())
    for idx, (market_ticker, mrows) in enumerate(markets, start=1):
        row_amb: dict[str, bool] = {}
        need_fetch = False
        q_start = float("inf")
        q_end = float("-inf")
        mt_windows = overlap_windows.get(market_ticker, [])
        for r in mrows:
            rid = str(r["rfq_id"])
            r_ts = float(r["ts"])
            r_del = float(r["deleted_ts"]) if r["deleted_ts"] is not None else None
            r_end = r_del if r_del is not None else r_ts + fallback_duration_s
            w_start = r_ts - 2.0
            w_end = r_end + 3.0
            is_amb = any(
                oid != rid and o_ts <= w_end and o_end >= w_start
                for oid, o_ts, o_end in mt_windows
            )
            row_amb[rid] = is_amb
            if not is_amb:
                need_fetch = True
                if w_start < q_start:
                    q_start = w_start
                if w_end > q_end:
                    q_end = w_end

        trades: list[dict[str, Any]] = []
        fetch_err: str | None = None
        if need_fetch:
            for attempt in range(6):
                wait_gap = max(min_interval, backoff_s)
                if last_call > 0.0:
                    rem = wait_gap - (time.monotonic() - last_call)
                    if rem > 0.0:
                        time.sleep(rem)
                last_call = time.monotonic()
                http_calls += 1
                try:
                    trades = list(
                        client.trades(
                            ticker=market_ticker,
                            min_ts=int(q_start) - 1,
                            max_ts=int(q_end) + 2,
                        )
                    )
                    backoff_s = 0.0
                    fetch_err = None
                    break
                except KalshiError as exc:
                    if exc.status == 429:
                        rate_limits += 1
                        backoff_s = min(60.0, max(2.0, backoff_s * 2.0 if backoff_s > 0.0 else 2.0))
                        fetch_err = str(exc)[:300]
                        if attempt < 5:
                            continue
                    fetch_err = str(exc)[:300]
                    break
                except Exception as exc:
                    fetch_err = repr(exc)[:300]
                    break

        checked_ts = time.time()
        for r in mrows:
            rid = str(r["rfq_id"])
            r_ts = float(r["ts"])
            r_del = float(r["deleted_ts"]) if r["deleted_ts"] is not None else None
            if row_amb[rid]:
                out = rfq_pricer.match_rfq_trades(
                    rfq_id=rid,
                    ts=r_ts,
                    deleted_ts=r_del,
                    p_mid=float(r["p_mid"]),
                    yes_bid=float(r["yes_bid"]),
                    no_bid=float(r["no_bid"]),
                    trades=(),
                    ambiguous=True,
                    fallback_duration_s=fallback_duration_s,
                )
            elif fetch_err is not None:
                out = rfq_pricer.RfqTradeOutcome(
                    rfq_id=rid,
                    status="error",
                    error_detail=fetch_err,
                )
            else:
                out = rfq_pricer.match_rfq_trades(
                    rfq_id=rid,
                    ts=r_ts,
                    deleted_ts=r_del,
                    p_mid=float(r["p_mid"]),
                    yes_bid=float(r["yes_bid"]),
                    no_bid=float(r["no_bid"]),
                    trades=trades,
                    ambiguous=False,
                    fallback_duration_s=fallback_duration_s,
                )
            pending_writes.append(
                [
                    out.rfq_id,
                    market_ticker,
                    r_ts,
                    r_del,
                    checked_ts,
                    out.status,
                    out.trade_count,
                    out.contracts,
                    out.taker_outcome_side,
                    out.maker_price,
                    out.our_bid,
                    out.would_win,
                    out.gap,
                    out.winner_margin,
                    out.our_margin,
                    out.error_detail,
                ]
            )
        if len(pending_writes) >= 50:
            flush_writes()
        if idx % 250 == 0 or idx == len(markets):
            print(
                json.dumps(
                    {
                        "backfill_progress": idx,
                        "markets_total": len(markets),
                        "http_calls": http_calls,
                        "rate_limits": rate_limits,
                    }
                ),
                flush=True,
            )

    flush_writes()
    con.close()
    report = build_report(db_path, min_ts=min_ts)
    report["backfill_meta"] = {
        "rows_processed": len(pending_rows),
        "markets_processed": len(markets),
        "http_calls": http_calls,
        "rate_limits": rate_limits,
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=DEFAULT_SHADOW_DB)
    parser.add_argument("--key-dir", default=DEFAULT_PROD_KEY_DIR)
    parser.add_argument("--min-ts", type=float, default=POST_DEPTH_GUARD_TS)
    parser.add_argument("--max-rps", type=float, default=2.0)
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    if args.report_only:
        res = build_report(args.db, min_ts=args.min_ts)
    else:
        res = backfill_outcomes(args.db, args.key_dir, min_ts=args.min_ts, max_rps=args.max_rps)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
