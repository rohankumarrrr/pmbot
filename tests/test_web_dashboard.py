from __future__ import annotations

import gzip
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

import pytest

from pmbot.ledger.db import Ledger
from pmbot.sbe_shadow import SCHEMA_SQL as SBE_SCHEMA
from pmbot.web.collectors import (
    POST_ADVERSE_ONLY_TS,
    POST_QUEUE_AHEAD_TS,
    MarketMetaCache,
    collect_bot_ledger,
    collect_gates_and_research,
    collect_latest_cf_ticks_from_tape,
    collect_sbe_demo,
    collect_sbe_engines,
    sanitize_text,
)
from pmbot.web.readonly_db import open_readonly
from pmbot.web.server import DashboardHTTPServer, DashboardStore


class _StaticAssetRefs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stylesheets: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "link" and attr.get("rel") == "stylesheet" and attr.get("href"):
            self.stylesheets.append(attr["href"])
        elif tag == "script" and attr.get("src"):
            self.scripts.append(attr["src"])


def _build_synthetic_sbe_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(SBE_SCHEMA)
    t0 = POST_QUEUE_AHEAD_TS + 120.0
    con.execute(
        """INSERT INTO sbe_heartbeats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (t0, 50000, 2100.5, 22.0, 55.0, 12, 8, 1.85, 1, 1, '{"queue_drained": 4}', 10000, 1200, 900, 4500, 20, 40),
    )
    con.execute(
        """INSERT INTO sbe_heartbeats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (t0 + 48 * 3600, 900000, 2400.0, 19.5, 48.0, 14, 9, 4.5, 1, 1, '{"queue_drained": 6}', 20000, 2400, 1800, 9000, 40, 80),
    )
    con.execute("INSERT INTO sbe_lp_accruals (ts, ticker, accrued_usd, delta_usd, active_quotes) VALUES (?,?,?,?,?)", (t0, "SYNTH-MKT-A", 1.4, 1.4, 2))
    con.execute("INSERT INTO sbe_lp_accruals (ts, ticker, accrued_usd, delta_usd, active_quotes) VALUES (?,?,?,?,?)", (t0 + 300, "SYNTH-MKT-B", 0.55, 0.55, 1))
    con.execute(
        """INSERT INTO sbe_lp_quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("cid-1", "SYNTH-MKT-A", "SYNTH", "yes", 0.50, 10.0, 0, 50.0, 100.0, t0, None, "resting", None),
    )
    con.execute(
        """INSERT INTO sbe_lp_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("f-real", "cid-1", "SYNTH-MKT-A", "yes", 0.50, 10.0, 0, t0 + 60, 0.48, 0, None),
    )
    con.execute(
        """INSERT INTO sbe_lp_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("f-dup-ghost", "cid-1", "SYNTH-MKT-A", "yes", 0.50, 10.0, 0, t0 + 61, 0.48, 1, "queue_drained"),
    )
    con.execute(
        """INSERT INTO sbe_lp_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        ("f-real-ghost", "cid-2", "SYNTH-MKT-B", "no", 0.40, 20.0, 0, t0 + 90, 0.70, 1, "sweep_detected"),
    )
    con.execute(
        """INSERT INTO sbe_rfq_signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("rfq-1", t0, "SYNTH-MVE-1", "KXMVECROSS-R", 3, 0, 10, 10.0, 0.19, 0.20, 0.21, 0.16, 0.76, 1, "[]", "[]", None),
    )
    con.execute(
        """INSERT INTO sbe_rfq_signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("rfq-2", t0 + 5, "SYNTH-MVE-2", "KXMVECROSS-R", 2, 0, 5, 5.0, 0.49, 0.50, 0.51, 0.0, 0.0, 0, '["no_bid"]', "[]", None),
    )
    for i in range(6):
        ev = f"KXBTCD-SYNTH{i}"
        tk = f"{ev}-T50000"
        con.execute(
            """INSERT INTO sbe_crypto_signals (ts, ticker, event_ticker, index_id, spot, strike, tau_sec, realized_vol, implied_vol, fair_prob, market_bid, market_ask, edge, side, delta_cancel_usd, status, cancel_reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (t0 + i * 300, tk, ev, "BRTI", 50000.0 + i * 10.0, 50000.0, 1800.0, 0.5, 0.9, 0.65, 0.50, 0.54, 0.13, "yes", 40.0, "filled", None),
        )
        con.execute(
            """INSERT INTO sbe_crypto_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (f"cf-real-{i}", i + 1, tk, ev, "yes", 0.50, 10.0, t0 + i * 300 + 30, 50010.0, 0, None),
        )
        con.execute(
            """INSERT INTO sbe_crypto_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (f"cf-dup-{i}", i + 1, tk, ev, "yes", 0.50, 10.0, t0 + i * 300 + 40, 50010.0, 0, None),
        )
        gt = f"KXSOLD-SYNTH{i}-T60"
        con.execute(
            """INSERT INTO sbe_crypto_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (f"cf-ghost-{i}", i + 100, gt, f"KXSOLD-SYNTH{i}", "yes", 0.60, 10.0, t0 + i * 300 + 50, 59.5, 1, "adverse_spot"),
        )
    con.execute(
        """INSERT INTO sbe_weather_signals (ts, ticker, event_ticker, icao, target_date, observed_max_f, forecast_rem_max_f, hard_state, fair_prob, market_bid, market_ask, edge, recommended_side, recommended_price, is_favorite_maker)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (t0, "KXHIGHNY-SYNTH-T70", "KXHIGHNY-SYNTH", "KNYC", "2026-12-06", 72.0, 73.0, "dead", 0.0, 0.01, 0.02, -0.015, "no", 0.98, 1),
    )
    con.commit()
    con.close()


def _build_synthetic_workspace(tmp_path: Path) -> Path:
    (tmp_path / "data" / "tape").mkdir(parents=True)
    (tmp_path / "logs").mkdir(parents=True)
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "docs").mkdir(parents=True)
    (tmp_path / "research" / "out").mkdir(parents=True)

    _build_synthetic_sbe_db(tmp_path / "data" / "sbe_shadow.sqlite")

    for name in ("settings.yaml", "live.yaml", "twin.yaml", "demo.yaml"):
        src = Path("config") / name
        content = src.read_text(encoding="utf-8")
        if name == "settings.yaml":
            content = content.replace("data/ledger.sqlite", str(tmp_path / "data" / "ledger.sqlite"))
        elif name == "twin.yaml":
            content = content.replace("data/ledger_twin.sqlite", str(tmp_path / "data" / "ledger_twin.sqlite"))
        elif name == "demo.yaml":
            content = content.replace("data/ledger_demo.sqlite", str(tmp_path / "data" / "ledger_demo.sqlite"))
        (tmp_path / "config" / name).write_text(content, encoding="utf-8")
    (tmp_path / "config" / "gates.yaml").write_text(Path("config/gates.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    led = Ledger(tmp_path / "data" / "ledger.sqlite")
    ts = int(time.time())
    led.execute(
        "INSERT INTO equity_history VALUES (?,?,?,?,?,?,?,?)",
        ("shadow", ts - 600, 950.0, 50.0, 1000.0, 40.0, 2.5, None),
    )
    led.execute(
        "INSERT INTO equity_history VALUES (?,?,?,?,?,?,?,?)",
        ("shadow", ts, 955.0, 50.0, 1005.0, 40.0, 3.1, None),
    )
    led.set_state("lp_last_step:shadow", ts)
    led.close()

    (tmp_path / "docs" / "STATUS.md").write_text(
        "## 2026-12-06 02:58 CST (6-hourly; Experiment 12 promoted)\n- Live Equity **$48.57**, cash **$43.29**. Verified Kalshi credits remain **$4.75**.\n",
        encoding="utf-8",
    )
    (tmp_path / "logs" / "sbe_shadow.log").write_text('{"sbe_shadow_heartbeat":{"events_per_sec":2100}}\n', encoding="utf-8")

    tape_line = json.dumps(
        {
            "type": "CfBenchmarks5HzEvent",
            "recv_ts_ms": int(time.time() * 1000),
            "data": {"index_id": "BRTI", "value_usd": 50123.45, "source_ts_ms": int(time.time() * 1000)},
        }
    )
    gz_bytes = gzip.compress((tape_line + "\n").encode("utf-8"))
    (tmp_path / "data" / "tape" / "prod_sbe_test_0001.jsonl.gz").write_bytes(gz_bytes)
    return tmp_path


def test_readonly_sqlite_blocks_writes_and_never_creates_missing_db(tmp_path):
    db_path = tmp_path / "ro_test.sqlite"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    con.execute("INSERT INTO items VALUES (1, 'ok')")
    con.commit()
    con.close()

    with open_readonly(db_path) as db:
        assert db.one("PRAGMA query_only")[0] == 1
        assert db.one("SELECT val FROM items WHERE id = 1")["val"] == "ok"
        with pytest.raises(sqlite3.OperationalError):
            db.conn.execute("INSERT INTO items VALUES (2, 'nope')")

    missing = tmp_path / "does_not_exist.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        with open_readonly(missing):
            pass
    assert not missing.exists()


def test_sanitize_text_strips_hosts_ips_emails_and_home_paths():
    raw = "ssh ubuntu@10.20.30.40 https://box.example.ts.net:8787 /home/alice/pmbot user@example.com /Users/bob/key"
    clean = sanitize_text(raw)
    assert "10.20.30.40" not in clean
    assert "ts.net" not in clean
    assert "alice" not in clean
    assert "bob" not in clean
    assert "user@example.com" not in clean


def test_tape_scanner_handles_truncated_active_gzip_stream(tmp_path):
    tape_dir = tmp_path / "tape"
    tape_dir.mkdir()
    now_ms = int(time.time() * 1000)
    lines = [
        json.dumps({"type": "CfBenchmarks5HzEvent", "recv_ts_ms": now_ms, "data": {"index_id": "BRTI", "value_usd": 45000.5, "source_ts_ms": now_ms}}),
        json.dumps({"type": "CfBenchmarks5HzEvent", "recv_ts_ms": now_ms + 200, "data": {"index_id": "BRTI", "value_usd": 45010.0, "source_ts_ms": now_ms + 200}}),
    ]
    full_gz = gzip.compress(("\n".join(lines) + "\n").encode("utf-8"))
    (tape_dir / "prod_sbe_active.jsonl.gz").write_bytes(full_gz[:-10])
    latest, bars = collect_latest_cf_ticks_from_tape(tape_dir, max_files=2, bar_seconds=60)
    assert "BRTI" in latest
    assert latest["BRTI"]["price"] >= 45000.5
    assert len(bars["BRTI"]) >= 1


def test_sbe_engines_collector_deduplicates_ghosts_and_computes_bootstrap_ci(tmp_path):
    ws = _build_synthetic_workspace(tmp_path)

    def fake_fetch(tickers: list[str]) -> dict[str, dict]:
        out = {}
        for t in tickers:
            if t == "SYNTH-MKT-A":
                out[t] = {"ticker": t, "status": "open", "result": "", "yes_bid": 0.47, "yes_ask": 0.49, "last_price": 0.48}
            elif t == "SYNTH-MKT-B":
                out[t] = {"ticker": t, "status": "open", "result": "", "yes_bid": 0.69, "yes_ask": 0.71, "last_price": 0.70}
            elif t.startswith("KXBTCD-SYNTH"):
                out[t] = {"ticker": t, "status": "finalized", "result": "yes"}
            elif t.startswith("KXSOLD-SYNTH"):
                out[t] = {"ticker": t, "status": "finalized", "result": "no"}
            elif t == "KXHIGHNY-SYNTH-T70":
                out[t] = {"ticker": t, "status": "finalized", "result": "no"}
        return out

    cache = MarketMetaCache(fetcher=fake_fetch)
    res = collect_sbe_engines(ws / "data" / "sbe_shadow.sqlite", ws / "data" / "tape", cache)
    e1 = res["engine1_lip"]
    assert e1["payable_markets_count"] == 1
    assert e1["real_fills_count"] == 1
    assert e1["counterfactual_saves_count"] == 1
    assert e1["real_fills_mtm_usd"] == pytest.approx(-0.20, abs=0.01)

    e2 = res["engine2_rfq"]
    assert e2["dedup_evaluated"] == 2
    assert e2["dedup_quoted"] == 1

    e3_qa = res["engine3_crypto"]["cohorts"]["post_queue_ahead"]
    assert e3_qa["shielded"]["summary"]["trades"] == 6
    assert e3_qa["shielded"]["summary"]["win_rate"] == 100.0
    assert e3_qa["shielded"]["summary"]["statistically_positive"] is True
    assert e3_qa["ghost"]["summary"]["trades"] == 6
    assert e3_qa["ghost"]["summary"]["roi_pct"] == -100.0

    e4 = res["engine4_weather"]
    assert e4["accuracy"]["dead"]["wins"] == 1
    assert e4["accuracy"]["dead"]["win_rate"] == 100.0


def test_dashboard_http_and_sse_server_end_to_end(tmp_path):
    ws = _build_synthetic_workspace(tmp_path)
    cache = MarketMetaCache(fetcher=lambda tickers: {})
    store = DashboardStore(
        root_dir=ws,
        fast_interval_s=0.2,
        full_interval_s=1.0,
        allow_ssh=False,
        market_cache=cache,
    )
    store.start()
    httpd = DashboardHTTPServer(("127.0.0.1", 0), store)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200
            assert "<title>pmbot" in html
            assert "lightweight-charts.standalone.production.js" in html

        refs = _StaticAssetRefs()
        refs.feed(html)
        stylesheets = [href for href in refs.stylesheets if href.startswith("/static/")]
        scripts = [src for src in refs.scripts if src.startswith("/static/")]
        assert stylesheets and scripts
        for asset in stylesheets + scripts:
            with urllib.request.urlopen(f"{base}{asset}", timeout=5) as r:
                assert r.status == 200, asset
                assert r.read(), asset

        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/static/../../pyproject.toml", timeout=5)
        assert exc.value.code == 404

        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as r:
            health = json.loads(r.read().decode("utf-8"))
            assert health["status"] == "ok"
            assert health["readonly_db"] is True

        with urllib.request.urlopen(f"{base}/api/snapshot", timeout=5) as r:
            snap = json.loads(r.read().decode("utf-8"))
            assert snap["readonly_db"] is True
            assert snap["sbe"]["available"] is True
            assert "paper" in snap["fleet"]
            assert len(snap["gates"]) >= 5

        with urllib.request.urlopen(f"{base}/api/stream", timeout=5) as r:
            assert "text/event-stream" in r.headers.get("Content-Type", "")
            events_seen: list[str] = []
            for _ in range(12):
                line = r.readline().decode("utf-8")
                if line.startswith("event:"):
                    events_seen.append(line.strip())
                if "event: snapshot" in events_seen and "event: pulse" in events_seen:
                    break
            assert "event: snapshot" in events_seen
            assert "event: pulse" in events_seen
    finally:
        store.stop()
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=2.0)


def test_collect_sbe_demo_and_dynamic_demo_gate_card(tmp_path):
    from pmbot.sbe_demo import DEMO_SCHEMA

    ws = _build_synthetic_workspace(tmp_path)
    demo_db = ws / "data" / "sbe_demo.sqlite"
    con = sqlite3.connect(demo_db)
    con.executescript(DEMO_SCHEMA)
    t0 = time.time() - 12 * 3600
    con.execute(
        """INSERT INTO sbe_demo_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("sbe-cls-1", "ex-1", "cls", "MKT-A", "yes", 0.49, 5.0, 1, "resting", None, 42.5, None, t0 + 10, t0 + 910, None),
    )
    con.execute(
        """INSERT INTO sbe_demo_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("sbe-lip-1", "ex-2", "lip", "MKT-B", "no", 0.60, 10.0, 0, "cancelled", "queue_drained", 38.0, 29.5, t0, t0 + 900, t0 + 60),
    )
    for i in range(12):
        con.execute(
            """INSERT INTO sbe_demo_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (f"f-{i}", "sbe-lip-1", "ex-2", "lip", "MKT-B", "no", 0.60, 2.0, 0.0, t0 + i * 60, "rest_reconcile"),
        )
    for i in range(25):
        con.execute(
            """INSERT INTO sbe_demo_reconcile VALUES (?,?,?,?,?,?,?,?,?)""",
            (t0 + i * 1800, 1, 1, 0, 0, 0, 250.0, 0.0, "og-1"),
        )
    con.commit()
    con.close()

    demo = collect_sbe_demo(ws)
    assert demo["available"] is True
    assert demo["fake_money"] is True
    assert demo["closing_resting"] == 1
    assert demo["fills"]["count"] == 12
    assert demo["reconcile_totals"]["checks"] == 25
    assert demo["reconcile_totals"]["total_drift"] == 0
    assert demo["latency_ms"]["avg_place"] == pytest.approx(40.25)
    assert demo["latency_ms"]["avg_cancel"] == pytest.approx(29.5)

    gates_res = collect_gates_and_research(ws, {"uptime_hours": 100.0}, {}, sbe_demo=demo)
    gate_by_id = {g["id"]: g for g in gates_res["gates"]}
    assert gate_by_id["sbe_demo_exec"]["status"] == "RUNNING"
    assert gate_by_id["sbe_demo_exec"]["criteria"][1]["met"] is True
    assert gate_by_id["sbe_demo_exec"]["criteria"][3]["met"] is True


def test_bot_ledger_lists_every_resting_order_and_open_position_its_counts_report(tmp_path):
    ws = _build_synthetic_workspace(tmp_path)
    led = Ledger(ws / "data" / "ledger.sqlite")
    ts = int(time.time())
    held, bids, offers = 35, 45, 6
    for i in range(held):
        tk = f"SYNTH-HELD-{i}"
        led.insert("markets", {"ticker": tk, "title": f"Synthetic held market {i}?", "status": "active", "close_ts": ts + 86400})
        led.insert(
            "orders",
            {"client_order_id": f"held-{i}", "decision_id": f"d-held-{i}", "ticker": tk, "side": "yes", "price": 0.4,
             "contracts": 10, "mode": "shadow", "status": "filled", "created_ts": ts - 3600},
        )
        led.insert(
            "fills",
            {"id": f"f-held-{i}", "client_order_id": f"held-{i}", "ticker": tk, "side": "yes", "price": 0.4,
             "contracts": 10.0, "fee": 0.0, "ts": ts - 3000, "simulated": 1},
        )
    for i in range(bids + offers):
        closing = i >= bids
        tk = f"SYNTH-HELD-{i - bids}" if closing else f"SYNTH-BID-{i}"
        led.insert(
            "decisions",
            {"id": f"d-rest-{i}", "kind": "lp_close" if closing else "lp_quote", "ticker": tk, "mode": "shadow",
             "strategy": "lp", "reasons": json.dumps(["reward_day=0.25"])},
        )
        led.insert(
            "orders",
            {"client_order_id": f"rest-{i}", "decision_id": f"d-rest-{i}", "ticker": tk, "side": "no" if closing else "yes",
             "price": 0.55 if closing else 0.3, "contracts": 10, "mode": "shadow", "status": "resting", "created_ts": ts - 60},
        )
    led.close()

    bot = collect_bot_ledger("paper", ws / "config" / "settings.yaml", root_dir=ws, provenance="PAPER_SIM")

    assert bot["open_positions_count"] == held
    assert len(bot["open_positions"]) == held
    assert bot["resting_quotes_count"] == bids
    assert bot["closing_offers_count"] == offers
    assert len(bot["resting_quotes"]) == bids + offers
    assert sum(q["closing"] for q in bot["resting_quotes"]) == offers
