from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from pmbot.sbe_demo import DEMO_SCHEMA
from pmbot.sbe_live import LIVE_RISK_SCHEMA
from pmbot.web.collectors import collect_sbe_demo, collect_sbe_live
from test_web_dashboard import _titles_cache


def _seed_orders_and_fills(con: sqlite3.Connection, now: float) -> None:
    """Insert synthetic orders exercising every status edge case."""
    start = now - 3600.0
    orders = [
        # Active opening resting order (valid lease)
        ("ord-rest-open", "ex-1", "lip", "SYNTH-A", "no", 0.50, 10.0, 0, "resting", None, 40.0, None, start, now + 600, None),
        # Active closing resting order (valid lease)
        ("ord-rest-cls", "ex-2", "cls", "SYNTH-B", "yes", 0.50, 5.0, 1, "resting", None, 40.0, None, start, now + 600, None),
        # Active resting order with NULL expiry
        ("ord-rest-noexp", "ex-3", "lip", "SYNTH-C", "no", 0.50, 4.0, 0, "resting", None, 40.0, None, start, None, None),
        # Past-expiry opening resting order (0 fills -> expired)
        ("ord-exp-open", "ex-4", "lip", "SYNTH-D", "no", 0.50, 8.0, 0, "resting", None, 40.0, None, start - 7200, start - 6300, None),
        # Past-expiry closing resting order (0 fills -> expired, NOT in closing_resting)
        ("ord-exp-cls", "ex-5", "cls", "SYNTH-E", "yes", 0.50, 6.0, 1, "resting", None, 40.0, None, start - 7200, start - 6300, None),
        # Fully filled order saved as resting with past expiry -> filled (NOT expired, NOT resting_rows_past_expiry)
        ("ord-rest-filled", "ex-6", "lip", "SYNTH-F", "no", 0.50, 4.0, 0, "resting", None, 40.0, None, start - 7200, start - 6300, None),
        # Fully filled order saved as cancelled / queue_drained (single fill -> filled, NOT in cancel_reasons)
        ("ord-canc-full", "ex-7", "lip", "SYNTH-G", "no", 0.50, 4.0, 0, "cancelled", "queue_drained", 40.0, 30.0, start, now + 600, start + 30),
        # Fully filled order saved as cancelled / queue_drained (split fills -> filled)
        ("ord-canc-split", "ex-8", "lip", "SYNTH-H", "no", 0.50, 4.0, 0, "cancelled", "queue_drained", 40.0, 30.0, start, now + 600, start + 30),
        # Part-filled order saved as cancelled / queue_drained -> stays cancelled
        ("ord-canc-part", "ex-9", "lip", "SYNTH-I", "no", 0.50, 10.0, 0, "cancelled", "queue_drained", 40.0, 30.0, start, now + 600, start + 30),
        # Plain cancelled order (0 fills -> stays cancelled)
        ("ord-canc-zero", "ex-10", "lip", "SYNTH-J", "no", 0.50, 10.0, 0, "cancelled", "ref_moved", 40.0, 30.0, start, now + 600, start + 30),
        # Order saved as filled without fill rows -> stays filled
        ("ord-filled-plain", "ex-11", "wth", "SYNTH-K", "yes", 0.90, 4.0, 0, "filled", None, 40.0, None, start, now + 600, start + 40),
    ]
    con.executemany("INSERT INTO sbe_demo_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", orders)
    fills = [
        ("f-1", "ord-rest-filled", "ex-6", "lip", "SYNTH-F", "no", 0.50, 4.0, 0.0, start - 7100, "sbe_fill"),
        ("f-2", "ord-canc-full", "ex-7", "lip", "SYNTH-G", "no", 0.50, 4.0, 0.0, start + 29, "sbe_fill"),
        ("f-3a", "ord-canc-split", "ex-8", "lip", "SYNTH-H", "no", 0.50, 1.3, 0.0, start + 28, "sbe_fill"),
        ("f-3b", "ord-canc-split", "ex-8", "lip", "SYNTH-H", "no", 0.50, 2.7, 0.0, start + 29, "sbe_fill"),
        ("f-4", "ord-canc-part", "ex-9", "lip", "SYNTH-I", "no", 0.50, 3.0, 0.0, start + 25, "sbe_fill"),
    ]
    con.executemany("INSERT INTO sbe_demo_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)", fills)
    con.execute("INSERT INTO sbe_demo_reconcile VALUES (?,?,?,?,?,?,?,?,?)", (now - 10, 3, 3, 0, 0, 0, 250.0, 0.0, "og-1"))


def test_collect_sbe_demo_counts_filled_and_expired_orders_accurately(tmp_path: Path):
    now = time.time()
    db_path = tmp_path / "sbe_demo.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(DEMO_SCHEMA)
    _seed_orders_and_fills(con, now)
    con.commit()
    con.close()

    demo = collect_sbe_demo(tmp_path, demo_db=db_path)
    assert demo["available"] is True
    assert demo["orders_by_status"] == {
        "resting": 3,
        "expired": 2,
        "filled": 4,
        "cancelled": 2,
    }
    assert demo["closing_resting"] == 1


def test_collect_sbe_live_counts_filled_and_expired_orders_accurately(tmp_path: Path):
    now = time.time()
    db_path = tmp_path / "sbe_live.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(LIVE_RISK_SCHEMA)
    con.executescript(DEMO_SCHEMA)
    con.execute("INSERT INTO sbe_live_state VALUES (?,?,?)", ("peak_equity_usd", json.dumps(250.0), now - 10))
    con.execute("INSERT INTO sbe_live_state VALUES (?,?,?)", ("day_start_equity_usd", json.dumps(250.0), now - 3600))
    con.execute(
        "INSERT INTO sbe_live_equity VALUES (?,?,?,?,?,?,?,?,?)",
        (now - 10, 250.0, 250.0, 0.0, 0.0, 250.0, 250.0, 250.0, None),
    )
    _seed_orders_and_fills(con, now)
    con.commit()
    con.close()

    live = collect_sbe_live(tmp_path, market_cache=_titles_cache(), live_db=db_path)
    assert live["available"] is True
    assert live["orders_by_status"] == {
        "resting": 3,
        "expired": 2,
        "filled": 4,
        "cancelled": 2,
    }
    # Resting panel counts agree with orders_by_status["resting"]; fully filled past-expiry row is not counted as lapsed.
    assert live["resting_quotes_count"] + live["closing_offers_count"] == 3
    assert live["resting_rows_past_expiry"] == 2
    reasons = {(c["status"], c["reason"]): c["count"] for c in live["cancel_reasons"]}
    assert reasons == {
        ("expired", ""): 2,
        ("cancelled", "queue_drained"): 1,
        ("cancelled", "ref_moved"): 1,
    }


def test_collect_sbe_live_halted_bot_with_only_past_expiry_rows_shows_zero_waiting(tmp_path: Path):
    now = time.time()
    db_path = tmp_path / "sbe_live_halted.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(LIVE_RISK_SCHEMA)
    con.executescript(DEMO_SCHEMA)
    con.execute("INSERT INTO sbe_live_state VALUES (?,?,?)", ("halted_reason", json.dumps("drawdown"), now - 10))
    con.execute(
        "INSERT INTO sbe_live_equity VALUES (?,?,?,?,?,?,?,?,?)",
        (now - 10, 200.0, 200.0, 0.0, 0.0, 200.0, 250.0, 200.0, "drawdown"),
    )
    for i in range(3):
        con.execute(
            "INSERT INTO sbe_demo_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"old-{i}", f"ex-{i}", "lip", f"SYNTH-OLD-{i}", "no", 0.50, 5.0, 0, "resting", None, 40.0, None, now - 7200, now - 6300, None),
        )
    con.execute("INSERT INTO sbe_demo_reconcile VALUES (?,?,?,?,?,?,?,?,?)", (now - 10, 0, 0, 0, 0, 0, 200.0, 0.0, None))
    con.commit()
    con.close()

    live = collect_sbe_live(tmp_path, market_cache=_titles_cache(), live_db=db_path)
    assert live["orders_by_status"].get("resting", 0) == 0
    assert live["orders_by_status"] == {"expired": 3}
    assert live["resting_quotes_count"] == 0
    assert live["closing_offers_count"] == 0
    assert live["resting_rows_past_expiry"] == 3
