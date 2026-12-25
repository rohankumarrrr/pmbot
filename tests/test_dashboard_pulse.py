from __future__ import annotations

import gzip
import json
import os
import random
import sqlite3
import subprocess
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from pmbot.sbe_shadow import SCHEMA_SQL
from pmbot.web import collectors
from pmbot.web.collectors import (
    INDEX_ASSETS,
    SYSTEMD_UNITS,
    collect_latest_cf_ticks_from_tape,
    collect_sbe_fast,
    collect_systemd_services,
    collect_tape_inventory,
)
from pmbot.web.readonly_db import ReadOnlySQLite

T0 = 1_800_000_000.0
PULSE_READ, FULL_REFRESH_READ = (3, 60), (8, 300)
REAL_SYSTEMCTL_SHOW = collectors._systemctl_show
INDEX_LOOKUPS_WITHOUT_TAPE = len(INDEX_ASSETS)


@pytest.fixture(autouse=True)
def _no_systemctl(monkeypatch):
    monkeypatch.setattr(collectors, "_systemctl_show", lambda units: {})



def _heartbeat(ts: float, n: int) -> tuple:
    p50 = None if n % 7 == 0 else 20.0 + n % 13 / 10
    return (ts, n * 100, 2000 + n % 97 / 7, p50, 55.125, n % 40, n % 9, 1.5, 0, 0, '{"queue_drained": %d}' % n, n, n, n, n * 3, 0, 0)


def _add_heartbeats(con: sqlite3.Connection, rows: list[tuple]) -> None:
    con.executemany(f"INSERT OR REPLACE INTO sbe_heartbeats VALUES ({','.join('?' * 17)})", rows)
    con.commit()


@pytest.fixture
def folders(tmp_path):
    (tmp_path / "tape").mkdir()
    (tmp_path / "logs").mkdir()
    con = sqlite3.connect(tmp_path / "sbe.sqlite")
    con.executescript(SCHEMA_SQL)
    yield SimpleNamespace(con=con, args=(tmp_path / "sbe.sqlite", tmp_path / "tape", tmp_path / "logs"), tape=tmp_path / "tape")
    con.close()


def _plain_heartbeats(con: sqlite3.Connection) -> tuple:
    cur = con.execute("SELECT * FROM sbe_heartbeats ORDER BY ts")
    rows = [dict(zip([c[0] for c in cur.description], r)) for r in cur]
    if not rows:
        return 0.0, None, []
    last = dict(rows[-1])
    last["lp_shield_cancels"] = json.loads(last.pop("lp_shield_cancels_json"))
    series = [
        {
            "time": int(r["ts"]),
            "events_per_sec": round(r["events_per_sec"], 1),
            **{k: r[k] for k in ("wire_p50_ms", "wire_p95_ms", "books_tracked", "lp_active_quotes", "cf_ticks")},
        }
        for r in rows
    ]
    return round((rows[-1]["ts"] - rows[0]["ts"]) / 3600.0, 2), last, collectors._downsample(series, max_points=360)


def _assert_heartbeats_match(folders) -> None:
    pulse = collect_sbe_fast(*folders.args)
    got = (pulse["uptime_hours"], pulse["heartbeat"], pulse["telemetry_series"])
    assert json.dumps(got) == json.dumps(_plain_heartbeats(folders.con))


def test_heartbeats_match_a_full_read_at_every_size_and_after_every_kind_of_change(folders):
    _assert_heartbeats_match(folders)
    n = 0
    for size in (1, 2, 359, 360, 361, 719, 720, 721, 1500):
        _add_heartbeats(folders.con, [_heartbeat(T0 + 60.25 * i, i) for i in range(n, size)])
        n = size
        _assert_heartbeats_match(folders)
    after_clock_stepped_back = _heartbeat(T0 + 60.25 * 700 + 5, 9001)
    _add_heartbeats(folders.con, [after_clock_stepped_back])
    _assert_heartbeats_match(folders)
    replacing_the_last = _heartbeat(T0 + 60.25 * 1499, 9002)
    _add_heartbeats(folders.con, [replacing_the_last])
    _assert_heartbeats_match(folders)
    folders.con.execute("DELETE FROM sbe_heartbeats WHERE ts < ?", [T0 + 60 * 400])
    folders.con.commit()
    _assert_heartbeats_match(folders)
    folders.con.execute("DELETE FROM sbe_heartbeats")
    folders.con.commit()
    _assert_heartbeats_match(folders)


def test_a_replaced_database_is_read_afresh(folders, tmp_path):
    _add_heartbeats(folders.con, [_heartbeat(T0, 1), _heartbeat(T0 + 60, 2)])
    _assert_heartbeats_match(folders)
    other = sqlite3.connect(tmp_path / "other.sqlite")
    other.executescript(SCHEMA_SQL)
    _add_heartbeats(other, [_heartbeat(T0, 3), _heartbeat(T0 + 60, 4)])
    other.execute("PRAGMA journal_mode=DELETE")
    other.close()
    folders.con.execute("PRAGMA journal_mode=DELETE")
    folders.con.close()
    os.replace(tmp_path / "other.sqlite", folders.args[0])
    folders.con = sqlite3.connect(folders.args[0])
    _assert_heartbeats_match(folders)


def _count_sqlite_work(monkeypatch) -> dict[str, int]:
    work = {"rows": 0, "steps": 0}
    plain_query, plain_one = ReadOnlySQLite.query, ReadOnlySQLite.one

    def count_steps(db):
        def tick():
            work["steps"] += 10

        db.conn.set_progress_handler(tick, 10)

    def query(self, sql, params=()):
        count_steps(self)
        rows = plain_query(self, sql, params)
        work["rows"] += len(rows)
        return rows

    def one(self, sql, params=()):
        count_steps(self)
        work["rows"] += 1
        return plain_one(self, sql, params)

    monkeypatch.setattr(ReadOnlySQLite, "query", query)
    monkeypatch.setattr(ReadOnlySQLite, "one", one)
    return work


@pytest.mark.parametrize("size", [500, 5000])
def test_heartbeat_work_does_not_grow_with_the_table(folders, monkeypatch, size):
    _add_heartbeats(folders.con, [_heartbeat(T0 + 60 * i, i) for i in range(size)])
    collect_sbe_fast(*folders.args)
    work = _count_sqlite_work(monkeypatch)
    collect_sbe_fast(*folders.args)
    assert work["rows"] == 1 + INDEX_LOOKUPS_WITHOUT_TAPE
    assert work["steps"] < 1000
    work.update(rows=0, steps=0)
    _add_heartbeats(folders.con, [_heartbeat(T0 + 60 * size, size)])
    collect_sbe_fast(*folders.args)
    assert work["rows"] == 3 + INDEX_LOOKUPS_WITHOUT_TAPE



def _tape_lines(n: int, start: float = T0, seed: int = 0) -> bytes:
    rng = random.Random(seed)
    lines = []
    for i in range(n):
        ms = int(1000 * (start + i * 0.7))
        event = {"type": "OrderBookDelta", "recv_ts_ms": ms, "data": {"ticker": "SYNTH-Ü", "delta": rng.random()}}
        if i % 3 == 0:
            index_id = rng.choice(["BRTI", "ETHUSD_RTI", "SOLUSD_RTI", "OTHER"])
            value = rng.choice([rng.random() * 1e5, rng.random() * 1e5, None])
            event = {"type": "CfBenchmarks5HzEvent", "recv_ts_ms": ms, "data": {"index_id": index_id, "value_usd": value, "source_ts_ms": ms - 40}}
        lines.append(json.dumps(event, ensure_ascii=False))
    return ("\n".join(lines) + "\n").encode()


def _plain_ticks(tape_dir: Path, max_files: int, bar_seconds: int) -> tuple[dict, dict]:
    latest: dict = {}
    bars: dict = {idx: {} for idx, _ in INDEX_ASSETS}
    files = sorted((p for p in tape_dir.glob("*.jsonl.gz") if p.stat().st_size), key=lambda p: p.stat().st_mtime)
    for path in files[-max_files:]:
        per_file: dict = {}
        fh = gzip.open(path, "rt", encoding="utf-8", errors="ignore")
        while True:
            try:
                line = fh.readline()
            except (OSError, EOFError, zlib.error):
                break
            if not line:
                break
            if "CfBenchmarks5HzEvent" not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            data = rec.get("data") or {}
            idx, value, ms = data.get("index_id"), data.get("value_usd"), data.get("source_ts_ms") or rec.get("recv_ts_ms")
            if idx not in bars or value is None or not ms:
                continue
            value, ts = float(value), ms / 1000.0
            if idx not in latest or ts >= latest[idx]["ts"]:
                latest[idx] = {"index_id": idx, "price": value, "ts": ts}
            start = int(ts // bar_seconds) * bar_seconds
            per_file.setdefault((idx, start), []).append(value)
        fh.close()
        for (idx, start), values in per_file.items():
            bar = bars[idx].setdefault(start, {"time": start, "open": values[0], "high": values[0], "low": values[0], "close": 0})
            bar.update(high=max(bar["high"], *values), low=min(bar["low"], *values), close=values[-1])
    return latest, {idx: [b[k] for k in sorted(b)] for idx, b in bars.items()}


def _plain_inventory(tape_dir: Path) -> tuple:
    files = sorted((p.stat().st_mtime, p.stat().st_size, p.name) for p in tape_dir.glob("*.jsonl.gz"))
    return len(files), sum(f[1] for f in files), int(files[0][0]), int(files[-1][0]), [f[2] for f in files[-12:][::-1]]


def _assert_tape_matches(tape_dir: Path) -> None:
    for max_files, bar_seconds in (PULSE_READ, FULL_REFRESH_READ):
        got = collect_latest_cf_ticks_from_tape(tape_dir, max_files=max_files, bar_seconds=bar_seconds)
        assert got == _plain_ticks(tape_dir, max_files, bar_seconds)
    inv = collect_tape_inventory(tape_dir)
    names = [f["name"] for f in inv["recent_files"]]
    assert (inv["file_count"], inv["total_bytes"], inv["oldest_ts"], inv["newest_ts"], names) == _plain_inventory(tape_dir)


class _WriterWithSteppedMtimes:
    def __init__(self) -> None:
        self.now = time.time() - 50_000

    def write(self, path: Path, body: bytes) -> None:
        path.write_bytes(body)
        self.now += 2
        os.utime(path, (self.now, self.now))


def test_a_growing_tape_reads_the_same_as_a_fresh_read_at_every_cut(tmp_path):
    rng, writer = random.Random(3), _WriterWithSteppedMtimes()
    for f in range(4):
        path = tmp_path / f"t{f}.jsonl.gz"
        writer.write(path, b"")
        if f:
            _assert_tape_matches(tmp_path)
        body = gzip.compress(_tape_lines(600, T0 + 400 * f, seed=f), compresslevel=1)
        cuts = sorted({1, 5, 10, 11, len(body) - 9, len(body) - 3, *(rng.randrange(1, len(body)) for _ in range(7))})
        for cut in cuts:
            writer.write(path, body[:cut])
            _assert_tape_matches(tmp_path)
        final_flush_seen_only_after_rotation = body
        writer.write(path, final_flush_seen_only_after_rotation)
        if f >= 2:
            (tmp_path / f"t{f - 2}.jsonl.gz").unlink()
            _assert_tape_matches(tmp_path)


def test_a_cut_replaced_or_joined_tape_file_is_read_again(tmp_path):
    writer, path = _WriterWithSteppedMtimes(), tmp_path / "t.jsonl.gz"
    one, two = (gzip.compress(_tape_lines(n, seed=s)) for n, s in ((900, 1), (1500, 2)))
    unended = gzip.compress(_tape_lines(30, seed=5)[:-1])
    states = [one[:20_000], one[:9_000], one[:9_000], two[:9_000], two, one, one + two, one + two[:5_000], one + b"\0" * 20]
    for body in [*states, b"not gzip at all", unended[:-4], unended, unended + one, one[:300], one]:
        writer.write(path, body)
        _assert_tape_matches(tmp_path)


def test_a_damaged_tape_file_keeps_what_was_readable(tmp_path):
    rng, writer, path = random.Random(11), _WriterWithSteppedMtimes(), tmp_path / "t.jsonl.gz"
    body = gzip.compress(_tape_lines(1200, seed=4))
    raised_zlib_error = 0
    for _ in range(60):
        damaged = bytearray(body)
        damaged[rng.randrange(20, len(body))] ^= 1 << rng.randrange(8)
        try:
            gzip.decompress(bytes(damaged))
        except zlib.error:
            raised_zlib_error += 1
        except OSError:
            pass
        for cut in (len(body) // 2, len(body) - 100, len(body)):
            writer.write(path, bytes(damaged[:cut]))
            _assert_tape_matches(tmp_path)
    assert raised_zlib_error


def test_folders_alike_in_names_sizes_and_times_do_not_share_ticks(tmp_path):
    for name, price in (("a", 1111.5), ("b", 2222.5)):
        folder = tmp_path / name
        folder.mkdir()
        event = {"type": "CfBenchmarks5HzEvent", "recv_ts_ms": 1, "data": {"index_id": "BRTI", "value_usd": price, "source_ts_ms": 1000}}
        (folder / "t.jsonl.gz").write_bytes(gzip.compress(json.dumps(event).encode() + b"\n", compresslevel=0, mtime=0))
        os.utime(folder / "t.jsonl.gz", (T0, T0))
        os.utime(folder, (T0, T0))
    assert (tmp_path / "a/t.jsonl.gz").stat().st_size == (tmp_path / "b/t.jsonl.gz").stat().st_size
    for name in ("a", "b", "a"):
        _assert_tape_matches(tmp_path / name)


def test_a_second_folder_change_at_the_same_mtime_is_seen(tmp_path):
    writer, just_changed = _WriterWithSteppedMtimes(), time.time() + 5
    for name in ("t1.jsonl.gz", "t2.jsonl.gz"):
        writer.write(tmp_path / name, gzip.compress(_tape_lines(30)))
        os.utime(tmp_path, (just_changed, just_changed))
        _assert_tape_matches(tmp_path)


def test_two_threads_can_read_one_growing_folder(tmp_path):
    writer, path, errors = _WriterWithSteppedMtimes(), tmp_path / "t.jsonl.gz", []
    body = gzip.compress(_tape_lines(3000))
    writer.write(path, body[:50])
    done = threading.Event()

    def read(max_files: int, bar_seconds: int) -> None:
        try:
            while not done.is_set():
                collect_latest_cf_ticks_from_tape(tmp_path, max_files=max_files, bar_seconds=bar_seconds)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=read, args=a) for a in (PULSE_READ, PULSE_READ, FULL_REFRESH_READ)]
    for th in threads:
        th.start()
    for cut in range(100, len(body) + 400, 400):
        writer.write(path, body[:cut])
    done.set()
    for th in threads:
        th.join()
    assert errors == []
    _assert_tape_matches(tmp_path)


def test_a_pulse_reads_only_new_tape_and_looks_at_few_files(tmp_path, monkeypatch):
    writer = _WriterWithSteppedMtimes()
    old = gzip.compress(_tape_lines(60))
    for i in range(300):
        writer.write(tmp_path / f"old{i:03d}.jsonl.gz", old)
    path, body = tmp_path / "zz.jsonl.gz", gzip.compress(_tape_lines(4000))
    writer.write(path, body[:20_000])
    os.utime(tmp_path, (writer.now, writer.now))
    collect_latest_cf_ticks_from_tape(tmp_path, max_files=3, bar_seconds=60)
    collect_tape_inventory(tmp_path)

    work = {"unzipped": 0, "stat": 0, "listdir": 0, "whole": 0}
    plain_unzip, plain_stat, plain_listdir = zlib.decompressobj, os.stat, os.listdir

    def add(name, n=1):
        work[name] += n

    class CountingUnzip:
        def __init__(self, *a, **kw):
            self.z = plain_unzip(*a, **kw)

        def decompress(self, data):
            add("unzipped", len(data))
            return self.z.decompress(data)

        def __getattr__(self, name):
            return getattr(self.z, name)

    monkeypatch.setattr(zlib, "decompressobj", CountingUnzip)
    monkeypatch.setattr(os, "stat", lambda *a, **kw: add("stat") or plain_stat(*a, **kw))
    monkeypatch.setattr(os, "listdir", lambda *a: add("listdir") or plain_listdir(*a))
    monkeypatch.setattr(collectors, "_scan_whole_tape_file", lambda *a: add("whole") or ({}, {}))

    def pulse():
        work.update(dict.fromkeys(work, 0))
        collect_latest_cf_ticks_from_tape(tmp_path, max_files=3, bar_seconds=60)
        collect_tape_inventory(tmp_path)
        return dict(work)

    follower = collectors._tape_folder(tmp_path).followers["zz.jsonl.gz", 60]
    follower.unzip = CountingUnzip(wbits=31)
    follower.unzip.decompress(body[:20_000])
    quiet = pulse()
    assert quiet["unzipped"] == quiet["listdir"] == quiet["whole"] == 0
    assert quiet["stat"] < 20
    writer.write(path, body[:21_000])
    assert pulse()["unzipped"] == 1_000
    writer.write(tmp_path / "zzz.jsonl.gz", b"")
    os.utime(tmp_path, (writer.now, writer.now))
    after_rotation = pulse()
    assert (after_rotation["listdir"], after_rotation["unzipped"], after_rotation["whole"]) == (1, 0, 0)
    assert after_rotation["stat"] < 20


SHOWN = """MainPID=4321
MemoryCurrent=104857600
Id=pmbot-sbe-live.service
ActiveState=active
SubState=running
ActiveEnterTimestampMonotonic=5000000

MainPID=0
MemoryCurrent=[not set]
Id=pmbot-sbe-shadow.service
ActiveState=inactive
SubState=dead
ActiveEnterTimestampMonotonic=0

MainPID=0
MemoryCurrent=18446744073709551615
Id=pmbot-twin.service
ActiveState=failed
SubState=failed
ActiveEnterTimestampMonotonic=7000000
"""


@pytest.fixture
def systemctl(monkeypatch):
    monkeypatch.setattr(collectors, "_systemctl_show", REAL_SYSTEMCTL_SHOW)
    monkeypatch.setattr(collectors.time, "monotonic", lambda: 65.5)
    fake = SimpleNamespace(answer=SHOWN, calls=[])

    def run(cmd, **kw):
        fake.calls.append(cmd)
        if isinstance(fake.answer, Exception):
            raise fake.answer
        return subprocess.CompletedProcess(cmd, 0, stdout=fake.answer, stderr="")

    monkeypatch.setattr(collectors.subprocess, "run", run)
    return fake


def _unknown(unit: str) -> dict:
    return {"unit": unit, "active_state": "unknown", "sub_state": "unknown", "memory_mb": None, "uptime_s": None, "pid": None}


def test_one_systemctl_call_describes_every_unit(systemctl):
    units = ("pmbot-sbe-live", "pmbot-sbe-shadow", "pmbot-twin")
    assert collect_systemd_services(units) == [
        {"unit": "pmbot-sbe-live", "active_state": "active", "sub_state": "running", "memory_mb": 100.0, "uptime_s": 60, "pid": 4321},
        {"unit": "pmbot-sbe-shadow", "active_state": "inactive", "sub_state": "dead", "memory_mb": None, "uptime_s": None, "pid": None},
        {"unit": "pmbot-twin", "active_state": "failed", "sub_state": "failed", "memory_mb": None, "uptime_s": None, "pid": None},
    ]
    assert len(systemctl.calls) == 1
    collect_systemd_services()
    assert len(systemctl.calls) == 2 and set(SYSTEMD_UNITS) <= set(systemctl.calls[1])


def test_units_systemctl_did_not_answer_for_are_unknown(systemctl):
    systemctl.answer = SHOWN.split("\n\n")[1] + "\n"
    rows = collect_systemd_services(("pmbot-sbe-live", "pmbot-sbe-shadow"))
    assert rows[0] == _unknown("pmbot-sbe-live")
    assert rows[1]["active_state"] == "inactive"
    for answer in ("", FileNotFoundError("systemctl"), subprocess.TimeoutExpired("systemctl", 2.0)):
        systemctl.answer = answer
        assert collect_systemd_services() == [_unknown(u) for u in SYSTEMD_UNITS]
