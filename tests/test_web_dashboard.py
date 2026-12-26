from __future__ import annotations

import gzip
import json
import re
import socket
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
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
    collect_sbe_live,
    sanitize_text,
)
from pmbot.web.readonly_db import open_readonly
from pmbot.web import server as web_server
from pmbot.web.server import STATIC_DIR, DashboardHTTPServer, DashboardStore, run_server


class _StaticAssetRefs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stylesheets: list[str] = []
        self.scripts: list[str] = []
        self.links: dict[str, list[dict[str, str | None]]] = {}
        self.metas: dict[str, str | None] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "link" and attr.get("rel") == "stylesheet" and attr.get("href"):
            self.stylesheets.append(attr["href"])
        elif tag == "link" and attr.get("rel") and attr.get("href"):
            self.links.setdefault(str(attr["rel"]), []).append(attr)
        elif tag == "meta" and attr.get("name"):
            self.metas[str(attr["name"])] = attr.get("content")
        elif tag == "script" and attr.get("src"):
            self.scripts.append(attr["src"])


def _png_size(body: bytes) -> tuple[int, int]:
    assert body[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", body[16:24])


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
    con.execute(
        """INSERT INTO sbe_rfq_outcomes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("rfq-1", "SYNTH-MVE-1", 1797412000.0, 1797412002.0, 1797412007.0, "traded", 1, 10.0, "yes", 0.797, 0.76, 0, 0.037, 0.003, 0.04, None),
    )
    con.execute(
        """INSERT INTO sbe_rfq_outcomes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("rfq-win", "SYNTH-MVE-3", 1797412010.0, 1797412012.0, 1797412017.0, "traded", 1, 5.0, "yes", 0.70, 0.76, 1, -0.06, 0.10, 0.04, None),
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
        "## 2026-12-06 02:58 CST (6-hourly; Experiment 12 promoted)\n- Live Equity **$12.34**, cash **$11.02**. Verified Kalshi credits remain **$1.55**.\n",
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
    out_after = e2["outcomes"]["after_filter"]
    assert out_after["checked"] == 2
    assert out_after["traded"] == 2
    assert out_after["would_win"] == 1
    assert out_after["would_lose"] == 1
    assert out_after["median_our_margin_cents"] == pytest.approx(4.0)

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
            assert snap["fleet"]["sbe_live"]["available"] is False
            assert snap["fleet"]["sbe_live"]["provenance"] == "REAL_MONEY"
            assert "pmbot-sbe-live" in {s["unit"] for s in snap["pulse"]["services"]}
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


@contextmanager
def _starting_dashboard(root: Path, **intervals: float):
    store = DashboardStore(
        root_dir=root,
        fast_interval_s=intervals.get("fast", 60.0),
        full_interval_s=intervals.get("full", 60.0),
        allow_ssh=False,
        market_cache=MarketMetaCache(fetcher=lambda tickers: {}),
    )
    httpd = DashboardHTTPServer(("127.0.0.1", 0), store)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    store.start(wait_for_data=False)
    try:
        yield store, f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        store.stop()
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=2.0)


def _get_json(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _next_event(stream) -> tuple[str, dict]:
    while True:
        line = stream.readline().decode("utf-8")
        assert line, "stream closed"
        if line.startswith("event: "):
            return line[7:].strip(), json.loads(stream.readline()[len("data: ") :])


def _event_named(stream, name: str) -> dict:
    while True:
        kind, data = _next_event(stream)
        if kind == name:
            return data


def test_dashboard_answers_before_anything_is_collected_and_fills_in_as_data_lands(tmp_path, monkeypatch):
    gates = {"collect_sbe_fast": threading.Event(), "collect_sbe_engines": threading.Event()}
    collected: list[str] = []

    def held_back(name):
        real = getattr(web_server, name)

        def collect(*args, **kwargs):
            assert gates[name].wait(timeout=20)
            collected.append(name)
            return real(*args, **kwargs)

        return collect

    for name in gates:
        monkeypatch.setattr(web_server, name, held_back(name))

    try:
        with _starting_dashboard(_build_synthetic_workspace(tmp_path)) as (_, base):
            with urllib.request.urlopen(f"{base}/", timeout=5) as r:
                assert "<title>pmbot" in r.read().decode("utf-8")
            status, health = _get_json(f"{base}/api/health")
            assert (status, health["status"], health["pulse_seq"], health["snapshot_seq"]) == (200, "starting", 0, 0)
            for path in ("/api/pulse", "/api/snapshot"):
                status, body = _get_json(f"{base}{path}")
                assert (status, body["status"]) == (503, "starting"), path

            with urllib.request.urlopen(f"{base}/api/stream", timeout=20) as stream:
                kind, body = _next_event(stream)
                assert (kind, body["status"], body["last_error"]) == ("starting", "starting", None)
                assert collected == []

                gates["collect_sbe_fast"].set()
                assert "services" in _event_named(stream, "pulse")
                assert _get_json(f"{base}/api/pulse")[0] == 200
                assert _get_json(f"{base}/api/snapshot")[0] == 503

                gates["collect_sbe_engines"].set()
                snap = _event_named(stream, "snapshot")
                assert snap["sbe"]["available"] is True
                assert _get_json(f"{base}/api/snapshot") == (200, snap)
                assert _get_json(f"{base}/api/health")[1]["status"] == "ok"
                assert collected == ["collect_sbe_fast", "collect_sbe_engines"]

            with urllib.request.urlopen(f"{base}/api/stream", timeout=5) as late:
                assert [_next_event(late)[0], _next_event(late)[0]] == ["snapshot", "pulse"]
    finally:
        for gate in gates.values():
            gate.set()


@pytest.mark.parametrize("collector", ["collect_sbe_fast", "collect_sbe_engines"])
def test_a_failed_first_refresh_is_reported_and_retried(tmp_path, monkeypatch, collector):
    real, broken = getattr(web_server, collector), threading.Event()
    broken.set()

    def collect(*args, **kwargs):
        if broken.is_set():
            raise RuntimeError("synthetic failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(web_server, collector, collect)
    with _starting_dashboard(_build_synthetic_workspace(tmp_path), fast=0.05, full=0.05) as (_, base):
        with urllib.request.urlopen(f"{base}/api/stream", timeout=20) as stream:
            while "synthetic failure" not in str(_event_named(stream, "starting")["last_error"]):
                pass
            _, health = _get_json(f"{base}/api/health")
            assert health["status"] == "starting"
            assert "synthetic failure" in health["last_error"]
            broken.clear()
            assert _event_named(stream, "snapshot")["sbe"]["available"] is True
            assert _get_json(f"{base}/api/health")[1]["status"] == "ok"


def test_a_stream_waiting_for_the_first_snapshot_is_never_silent_long_enough_for_the_page_to_reconnect(tmp_path, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(web_server, "collect_sbe_fast", lambda *args: gate.wait(timeout=20) and {})
    waits: list[float] = []
    real_wait = DashboardStore.wait_for_update

    def short_wait(self, last_pulse, last_snapshot, timeout_s=15.0):
        waits.append(timeout_s)
        return real_wait(self, last_pulse, last_snapshot, timeout_s=0.02)

    monkeypatch.setattr(DashboardStore, "wait_for_update", short_wait)
    try:
        with _starting_dashboard(tmp_path) as (_, base):
            with urllib.request.urlopen(f"{base}/api/stream", timeout=5) as stream:
                assert [_next_event(stream)[0] for _ in range(4)] == ["starting"] * 4
    finally:
        gate.set()
    page = (STATIC_DIR / "js" / "main.js").read_text(encoding="utf-8")
    assert 'addEventListener("starting"' in page
    assert max(waits) * 1000 < int(re.search(r"STALE_AFTER_MS = (\d+)", page).group(1))


def test_run_server_fails_on_a_taken_port_before_collecting_anything(tmp_path, monkeypatch):
    calls: list[str] = []
    for name in ("collect_sbe_fast", "collect_sbe_engines"):
        monkeypatch.setattr(web_server, name, lambda *args, name=name: calls.append(name) or {})
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with pytest.raises(OSError):
            run_server(port=taken.getsockname()[1], root_dir=tmp_path, allow_ssh=False)
    assert calls == []


def test_stopping_during_a_refresh_waits_once_for_all_loops_not_once_per_loop(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(web_server.time, "monotonic", lambda: clock[0])

    class StuckThread:
        def join(self, timeout: float) -> None:
            clock[0] += timeout

    store = DashboardStore(root_dir=tmp_path, allow_ssh=False)
    store._threads.extend(StuckThread() for _ in range(3))
    store.stop()
    assert clock[0] - 100.0 == pytest.approx(2.0)


def test_home_screen_manifest_and_every_icon_serve_with_their_declared_type_and_size(tmp_path):
    store = DashboardStore(root_dir=tmp_path, allow_ssh=False, market_cache=MarketMetaCache(fetcher=lambda tickers: {}))
    httpd = DashboardHTTPServer(("127.0.0.1", 0), store)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def fetch(path: str) -> tuple[str, bytes]:
        with urllib.request.urlopen(f"{base}{path}", timeout=5) as r:
            assert r.status == 200, path
            return r.headers.get("Content-Type", ""), r.read()

    try:
        _, page = fetch("/")
        refs = _StaticAssetRefs()
        refs.feed(page.decode("utf-8"))
        assert refs.metas["theme-color"] == "#0A080D"
        assert refs.metas["apple-mobile-web-app-capable"] == "yes"
        assert refs.metas["mobile-web-app-capable"] == "yes"
        assert refs.metas["apple-mobile-web-app-status-bar-style"] == "black-translucent"
        assert refs.metas["apple-mobile-web-app-title"] == "pmbot"
        assert "viewport-fit=cover" in str(refs.metas["viewport"])

        [manifest_link] = refs.links["manifest"]
        manifest_type, manifest_body = fetch(str(manifest_link["href"]))
        assert manifest_type == "application/manifest+json"
        manifest = json.loads(manifest_body)
        assert manifest["name"] == manifest["short_name"] == "pmbot"
        assert manifest["display"] == "standalone"
        assert manifest["start_url"] == manifest["scope"] == "/"
        assert manifest["background_color"] == manifest["theme_color"] == "#0A080D"
        assert {icon["sizes"] for icon in manifest["icons"]} >= {"192x192", "512x512"}
        assert any(icon.get("purpose") == "maskable" for icon in manifest["icons"])

        declared = [(icon["src"], icon["type"], icon["sizes"]) for icon in manifest["icons"]]
        declared += [(str(link["href"]), str(link.get("type") or "image/png"), link.get("sizes")) for link in refs.links["icon"]]
        [touch] = refs.links["apple-touch-icon"]
        declared.append((str(touch["href"]), "image/png", "180x180"))
        for src, kind, sizes in declared:
            served_type, body = fetch(src)
            assert served_type == kind, src
            if kind == "image/png":
                width, height = _png_size(body)
                assert f"{width}x{height}" == sizes, src
            else:
                assert body.lstrip().startswith(b"<svg"), src
    finally:
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=2.0)


def test_collect_sbe_demo_and_dynamic_demo_gate_card(tmp_path):
    from pmbot.sbe_demo import DEMO_SCHEMA

    ws = _build_synthetic_workspace(tmp_path)
    demo_db = ws / "data" / "sbe_demo.sqlite"
    con = sqlite3.connect(demo_db)
    con.executescript(DEMO_SCHEMA)
    now = time.time()
    t0 = now - 12 * 3600
    con.execute(
        """INSERT INTO sbe_demo_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("sbe-cls-1", "ex-1", "cls", "MKT-A", "yes", 0.49, 5.0, 1, "resting", None, 42.5, None, t0 + 10, now + 900, None),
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
    assert gate_by_id["sbe_demo_exec"]["criteria"][3]["met"] is False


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


def _build_synthetic_sbe_live_db(path: Path, now: float, *, latest_age_s: float = 30.0, halted_reason: str | None = None) -> None:
    from pmbot.sbe_demo import DEMO_SCHEMA
    from pmbot.sbe_live import LIVE_RISK_SCHEMA

    con = sqlite3.connect(path)
    con.executescript(LIVE_RISK_SCHEMA)
    con.executescript(DEMO_SCHEMA)
    start = now - 3600.0
    latest = now - latest_age_s
    con.execute("INSERT INTO sbe_live_state VALUES (?,?,?)", ("peak_equity_usd", json.dumps(251.0), latest))
    con.execute("INSERT INTO sbe_live_state VALUES (?,?,?)", ("day_start_equity_usd", json.dumps(250.0), start))
    if halted_reason:
        con.execute("INSERT INTO sbe_live_state VALUES (?,?,?)", ("halted_reason", json.dumps(halted_reason), latest))
    con.execute(
        "INSERT INTO sbe_live_equity VALUES (?,?,?,?,?,?,?,?,?)",
        (start, 250.0, 250.0, 0.0, 0.0, 250.0, 250.0, 250.0, None),
    )
    con.execute(
        "INSERT INTO sbe_live_equity VALUES (?,?,?,?,?,?,?,?,?)",
        (latest, 230.0, 230.0, 0.0, 15.5, 245.5, 251.0, 250.0, halted_reason),
    )
    orders = [
        ("sbel-lip-a", "ex-a", "lip", "SYNTH-LIP-A", "no", 0.18, 50.0, 0, "resting", None, 40.0, None, start + 10, now + 600, None),
        ("sbel-wth-b", "ex-b", "wth", "SYNTH-WTH-B", "yes", 0.90, 16.0, 0, "resting", None, 41.0, None, start + 20, now + 600, None),
        ("sbel-cls-c", "ex-c", "cls", "SYNTH-LIP-C", "yes", 0.40, 10.0, 1, "resting", None, 42.0, None, start + 30, now + 600, None),
        ("sbel-lip-old", "ex-d", "lip", "SYNTH-LIP-D", "no", 0.30, 20.0, 0, "resting", None, 43.0, None, start - 7200, start - 6300, None),
        ("sbel-lip-x", "ex-e", "lip", "SYNTH-LIP-E", "no", 0.25, 40.0, 0, "cancelled", "ref_moved", 44.0, 30.0, start + 40, now + 600, start + 90),
        ("sbel-wth-y", "ex-f", "wth", "SYNTH-WTH-F", "no", 0.95, 15.0, 0, "canceled", None, 45.0, None, start + 50, now + 600, start + 120),
    ]
    con.executemany("INSERT INTO sbe_demo_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", orders)
    con.execute(
        "INSERT INTO sbe_demo_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("fill-1", "sbel-lip-a", "ex-a", "lip", "SYNTH-LIP-A", "no", 0.18, 10.0, 0.0, start + 600, "sbe_fill"),
    )
    con.execute("INSERT INTO sbe_demo_reconcile VALUES (?,?,?,?,?,?,?,?,?)", (latest, 3, 3, 0, 0, 0, 230.0, 0.0, "og-synth"))
    con.execute("INSERT INTO sbe_demo_events (ts, kind, detail) VALUES (?,?,?)", (start + 5, "fee_guard", '{"ok":true,"series_checked":14,"violations":[]}'))
    con.execute("INSERT INTO sbe_demo_events (ts, kind, detail) VALUES (?,?,?)", (start + 90, "batch_cancel", '{"count":1,"rtt_ms":30.0,"reasons":["ref_moved"]}'))
    con.commit()
    con.close()


def _titles_cache() -> MarketMetaCache:
    def fake_fetch(tickers: list[str]) -> dict[str, dict]:
        return {t: {"ticker": t, "status": "open", "result": "", "title": f"Synthetic question for {t}?"} for t in tickers}

    return MarketMetaCache(fetcher=fake_fetch)


def test_collect_sbe_live_reads_the_real_money_bot_from_its_own_database(tmp_path):
    now = time.time()
    db_path = tmp_path / "sbe_live.sqlite"
    _build_synthetic_sbe_live_db(db_path, now)

    live = collect_sbe_live(tmp_path, market_cache=_titles_cache(), live_db=db_path)

    assert live["available"] is True
    assert live["id"] == "sbe_live"
    assert live["provenance"] == "REAL_MONEY"
    assert live["status"] == "running"
    assert live["halted_reason"] is None
    assert live["initial_bankroll"] == 250.0
    assert live["equity"] == 245.5
    assert live["cash"] == 230.0
    assert live["open_value"] == 15.5
    assert live["positions_listed"] is False
    assert live["peak_equity"] == 251.0
    assert live["drawdown_floor"] == pytest.approx(200.8)
    assert live["daily_loss_floor"] == pytest.approx(230.0)

    quotes = {q["ticker"]: q for q in live["resting_quotes"]}
    assert set(quotes) == {"SYNTH-LIP-A", "SYNTH-WTH-B", "SYNTH-LIP-C"}
    assert live["resting_rows_past_expiry"] == 1
    assert quotes["SYNTH-LIP-A"]["contracts"] == 40.0
    assert quotes["SYNTH-LIP-A"]["filled_contracts"] == 10.0
    assert quotes["SYNTH-LIP-A"]["at_risk"] == pytest.approx(7.2)
    assert quotes["SYNTH-LIP-A"]["title"] == "Synthetic question for SYNTH-LIP-A?"
    assert quotes["SYNTH-WTH-B"]["at_risk"] == pytest.approx(14.4)
    assert quotes["SYNTH-LIP-C"]["closing"] is True
    assert quotes["SYNTH-LIP-C"]["at_risk"] == 0.0
    assert live["resting_quotes_count"] == 2
    assert live["closing_offers_count"] == 1
    assert live["resting_at_risk"] == pytest.approx(21.6)

    assert live["fills_total"] == 1
    assert live["fill_notional"] == pytest.approx(1.8)
    assert live["recent_fills"][0]["title"] == "Synthetic question for SYNTH-LIP-A?"
    assert live["orders_by_status"] == {"resting": 3, "expired": 1, "cancelled": 1, "canceled": 1}
    reasons = {(c["status"], c["reason"]): c["count"] for c in live["cancel_reasons"]}
    assert reasons == {("cancelled", "ref_moved"): 1, ("canceled", ""): 1, ("expired", ""): 1}
    assert [e["kind"] for e in live["risk_events"]] == ["fee_guard"]
    assert live["reconcile_latest"]["balance_usd"] == 230.0
    assert live["reconcile_latest"]["exchange_resting"] == 3
    assert live["consistency"] == "CONSISTENT"
    assert [p["equity"] for p in live["equity_series"]] == [250.0, 245.5]


def test_collect_sbe_live_reports_halted_and_stale_states(tmp_path):
    now = time.time()
    halted_db = tmp_path / "halted.sqlite"
    reason = "daily_loss: equity 229.00 < day floor 230.00 (8% below 250.00)"
    _build_synthetic_sbe_live_db(halted_db, now, halted_reason=reason)
    halted = collect_sbe_live(tmp_path, live_db=halted_db)
    assert halted["status"] == "halted"
    assert halted["halted_reason"] == reason
    assert halted["resting_quotes"][0]["title"] == halted["resting_quotes"][0]["ticker"]

    stale_db = tmp_path / "stale.sqlite"
    _build_synthetic_sbe_live_db(stale_db, now, latest_age_s=900.0)
    assert collect_sbe_live(tmp_path, live_db=stale_db)["status"] == "stale"


def test_collect_sbe_live_without_a_database_is_unavailable_and_creates_nothing(tmp_path):
    live = collect_sbe_live(tmp_path)
    assert live["available"] is False
    assert live["id"] == "sbe_live"
    assert live["provenance"] == "REAL_MONEY"
    assert not (tmp_path / "data" / "sbe_live.sqlite").exists()


def test_gate2_card_follows_the_real_money_bot(tmp_path):
    ws = _build_synthetic_workspace(tmp_path)
    locked = {g["id"]: g for g in collect_gates_and_research(ws, {}, {})["gates"]}["gate2_3"]
    assert locked["status"] == "LOCKED"

    db_path = ws / "data" / "sbe_live.sqlite"
    _build_synthetic_sbe_live_db(db_path, time.time())
    live = collect_sbe_live(ws)
    gate = {g["id"]: g for g in collect_gates_and_research(ws, {}, {"sbe_live": live})["gates"]}["gate2_3"]
    assert gate["status"] == "LIVE"
    assert gate["criteria"][1]["met"] is True
    assert gate["live"]["fills"] == 1
    assert gate["live"]["initial_bankroll"] == 250.0
    assert gate["progress_pct"] == pytest.approx(1.0)


def test_collect_sbe_live_reads_verified_credits_record_and_handles_missing_or_invalid(tmp_path):
    now = time.time()
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "data" / "sbe_live.sqlite"
    _build_synthetic_sbe_live_db(db_path, now)

    missing = collect_sbe_live(tmp_path, live_db=db_path)
    assert missing["verified_credits_usd"] is None
    assert missing["verified_credits_checked_at"] is None

    credits_file = tmp_path / "data" / "sbe_live_credits.json"
    credits_file.write_text(
        json.dumps(
            {
                "amount_usd": 10.88,
                "checked_at": "2026-12-16",
                "credits": [
                    {"date": "2026-12-15", "amount_usd": 4.12, "market": "Synthetic market A"},
                    {"date": "2026-12-16", "amount_usd": 6.76, "market": "Synthetic market B"},
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = collect_sbe_live(tmp_path, live_db=db_path)
    assert loaded["verified_credits_usd"] == pytest.approx(10.88)
    assert loaded["verified_credits_checked_at"] == "2026-12-16"

    for bad_payload in (
        "{not json",
        json.dumps({"amount_usd": True, "checked_at": "2026-12-16"}),
        json.dumps({"amount_usd": -1.0, "checked_at": "2026-12-16"}),
        json.dumps({"amount_usd": 10.88, "checked_at": "not-a-date"}),
        json.dumps(
            {
                "amount_usd": 10.88,
                "checked_at": "2026-12-16",
                "credits": [{"date": "2026-12-16", "amount_usd": 5.0, "market": "Mismatch"}],
            }
        ),
    ):
        credits_file.write_text(bad_payload, encoding="utf-8")
        invalid = collect_sbe_live(tmp_path, live_db=db_path)
        assert invalid["verified_credits_usd"] is None
        assert invalid["verified_credits_checked_at"] is None
