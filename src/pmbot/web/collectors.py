from __future__ import annotations

import collections
import gzip
import json
import math
import os
import re
import sqlite3
import statistics
import subprocess
import threading
import time
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np
import yaml

from .. import config as pm_config
from ..kalshi.client import PROD, KalshiClient
from ..lp import match_accruals_to_periods
from ..sbe_live import LiveSBEConfig
from .readonly_db import ReadOnlySQLite, open_readonly

POST_ADVERSE_ONLY_TS = 1796417700.0
POST_QUEUE_AHEAD_TS = 1796460840.0
POST_DEPTH_GUARD_TS = 1797385741.0
POST_SAME_WINDOW_TS = 1797411330.0
MIN_PAYOUT_USD = 1.0
MAX_SERIES_POINTS = 450
BOT_ORDER_AND_POSITION_LIST_LIMIT = 200
TAPE_QUOTA_BYTES = 2 * 1024 * 1024 * 1024
TAPE_TICK_EVENT = "CfBenchmarks5HzEvent"
TAPE_CHUNK_BYTES = 128 * 1024
TAPE_OVERLAP_BYTES = 64
TAPE_NEWEST_FILES_RECHECKED = 4
TAPE_FOLDER_SETTLED_AFTER_S = 1.0
HEARTBEAT_CHART_POINTS = 360
SBE_LIVE_STALE_AFTER_S = 300.0
SBE_LIVE_EXPIRED_GRACE_S = 120.0
SBE_LIVE_CANCEL_STATUSES = ("cancelled", "canceled", "expired", "closed_on_exchange")
SBE_LIVE_CREDITS_FILENAME = "sbe_live_credits.json"
SYSTEMD_UNITS = (
    "pmbot-sbe-live",
    "pmbot-sbe-shadow",
    "pmbot-sbe-demo",
    "pmbot-twin",
    "pmbot-paper",
    "pmbot-demo",
    "pmbot-dashboard",
)
INDEX_ASSETS = (
    ("BRTI", "BTC"),
    ("ETHUSD_RTI", "ETH"),
    ("SOLUSD_RTI", "SOL"),
)

_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_TS_NET_RE = re.compile(r"\b[a-zA-Z0-9.-]+\.ts\.net(?::\d+)?\b")
_SSH_TARGET_RE = re.compile(r"\b[a-zA-Z0-9._-]+@(?:\d{1,3}\.){3}\d{1,3}\b")
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_HOME_PATH_RE = re.compile(r"/(?:home|Users)/[a-zA-Z0-9._-]+/")


def sanitize_text(text: str) -> str:
    out = _SSH_TARGET_RE.sub("[remote]", text)
    out = _TS_NET_RE.sub("[tailnet]", out)
    out = _IP_RE.sub("[redacted-ip]", out)
    out = _EMAIL_RE.sub("[redacted-email]", out)
    out = _HOME_PATH_RE.sub("~/", out)
    return out


def _float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _round_or_none(value: Any, digits: int = 2) -> float | None:
    v = _float_or_none(value)
    return round(v, digits) if v is not None else None


def _downsample(items: list[dict[str, Any]], max_points: int = MAX_SERIES_POINTS) -> list[dict[str, Any]]:
    n = len(items)
    if n <= max_points:
        return items
    step = max(1, n // max_points)
    out = [items[i] for i in range(0, n, step)]
    if out[-1] is not items[-1]:
        out.append(items[-1])
    return out


def fetch_public_markets(tickers: list[str], timeout_s: float = 10.0) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    unique = sorted({t for t in tickers if t})
    if not unique:
        return out
    client = KalshiClient(PROD, timeout=timeout_s)
    try:
        for i in range(0, len(unique), 100):
            chunk = unique[i : i + 100]
            try:
                payload = client.get("/markets", tickers=",".join(chunk), limit=len(chunk))
            except Exception:
                continue
            for m in payload.get("markets") or []:
                ticker = m.get("ticker")
                if not ticker:
                    continue
                yes_bid = _float_or_none(m.get("yes_bid_dollars"))
                yes_ask = _float_or_none(m.get("yes_ask_dollars"))
                last_price = _float_or_none(m.get("last_price_dollars"))
                out[ticker] = {
                    "ticker": ticker,
                    "status": m.get("status") or "",
                    "result": m.get("result") or "",
                    "yes_bid": yes_bid,
                    "yes_ask": yes_ask,
                    "last_price": last_price,
                    "title": m.get("title") or ticker,
                    "close_time": m.get("close_time") or "",
                }
    finally:
        client.close()
    return out


@dataclass
class MarketMetaCache:
    refresh_interval_s: float = 300.0
    fetcher: Callable[[list[str]], dict[str, dict[str, Any]]] = fetch_public_markets
    settled: dict[str, dict[str, Any]] = field(default_factory=dict)
    open_items: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_refresh_ts: float = 0.0

    def resolve(self, tickers: list[str], now_ts: float | None = None) -> dict[str, dict[str, Any]]:
        now = time.time() if now_ts is None else now_ts
        unsettled = [t for t in set(tickers) if t and t not in self.settled]
        missing = [t for t in unsettled if t not in self.open_items]
        stale = (now - self.last_refresh_ts) >= self.refresh_interval_s
        to_fetch = unsettled if stale else missing
        if to_fetch:
            fetched = self.fetcher(to_fetch)
            for t, info in fetched.items():
                if info.get("result") in ("yes", "no"):
                    self.settled[t] = info
                    self.open_items.pop(t, None)
                else:
                    self.open_items[t] = info
            if stale or fetched:
                self.last_refresh_ts = now
        merged: dict[str, dict[str, Any]] = {}
        for t in tickers:
            if t in self.settled:
                merged[t] = self.settled[t]
            elif t in self.open_items:
                merged[t] = self.open_items[t]
        return merged


def _systemctl_show(units: tuple[str, ...]) -> dict[str, dict[str, str]]:
    try:
        out = subprocess.run(
            [
                "systemctl",
                "show",
                *units,
                "--property=Id,ActiveState,SubState,MemoryCurrent,ActiveEnterTimestampMonotonic,MainPID",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        ).stdout
    except Exception:
        return {}
    props_by_unit: dict[str, dict[str, str]] = {}
    for block in out.split("\n\n"):
        props: dict[str, str] = {}
        for line in block.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        props_by_unit[props.get("Id", "").removesuffix(".service")] = props
    return props_by_unit


def collect_systemd_services(units: tuple[str, ...] = SYSTEMD_UNITS) -> list[dict[str, Any]]:
    shown = _systemctl_show(units)
    rows: list[dict[str, Any]] = []
    for unit in units:
        props = shown.get(unit, {})
        info = {
            "unit": unit,
            "active_state": props.get("ActiveState", "unknown"),
            "sub_state": props.get("SubState", "unknown"),
            "memory_mb": None,
            "uptime_s": None,
            "pid": None,
        }
        mem = props.get("MemoryCurrent", "")
        if mem.isdigit() and int(mem) < (1 << 60):
            info["memory_mb"] = round(int(mem) / (1024 * 1024), 1)
        pid = props.get("MainPID", "")
        if pid.isdigit() and int(pid) > 0:
            info["pid"] = int(pid)
        mono = props.get("ActiveEnterTimestampMonotonic", "")
        if mono.isdigit() and int(mono) > 0 and info["active_state"] == "active":
            uptime_s = time.monotonic() - (int(mono) / 1_000_000.0)
            if uptime_s >= 0:
                info["uptime_s"] = int(uptime_s)
        rows.append(info)
    return rows


def collect_tape_inventory(tape_dir: Path, quota_bytes: int = TAPE_QUOTA_BYTES) -> dict[str, Any]:
    if not tape_dir.exists():
        return {
            "exists": False,
            "file_count": 0,
            "total_bytes": 0,
            "total_gb": 0.0,
            "quota_gb": round(quota_bytes / (1024**3), 2),
            "usage_pct": 0.0,
            "oldest_ts": None,
            "newest_ts": None,
            "recent_files": [],
        }
    tape = _tape_folder(tape_dir)
    with tape.lock:
        files = tape.files_oldest_first(tape_dir)
    total = sum(size for _, size, _ in files)
    recent = [
        {"name": name, "size_mb": round(size / (1024 * 1024), 2), "mtime": int(mtime)}
        for mtime, size, name in files[-12:][::-1]
    ]
    return {
        "exists": True,
        "file_count": len(files),
        "total_bytes": total,
        "total_gb": round(total / (1024**3), 3),
        "quota_gb": round(quota_bytes / (1024**3), 2),
        "usage_pct": round(min(100.0, 100.0 * total / max(1, quota_bytes)), 1),
        "oldest_ts": int(files[0][0]) if files else None,
        "newest_ts": int(files[-1][0]) if files else None,
        "recent_files": recent,
    }


def _add_tape_line(
    line: str,
    bar_seconds: int,
    latest: dict[str, dict[str, Any]],
    buckets: dict[str, dict[int, dict[str, float]]],
) -> None:
    try:
        rec = json.loads(line)
    except json.JSONDecodeError:
        return
    data = rec.get("data") or {}
    idx = data.get("index_id")
    val = _float_or_none(data.get("value_usd"))
    ts_ms = data.get("source_ts_ms") or rec.get("recv_ts_ms")
    if idx not in buckets or val is None or not ts_ms:
        return
    ts = float(ts_ms) / 1000.0
    prev = latest.get(idx)
    if prev is None or ts >= prev["ts"]:
        latest[idx] = {"index_id": idx, "price": val, "ts": ts}
    b = int(ts // bar_seconds) * bar_seconds
    bar = buckets[idx].get(b)
    if bar is None:
        buckets[idx][b] = {"time": b, "open": val, "high": val, "low": val, "close": val}
    else:
        if val > bar["high"]:
            bar["high"] = val
        if val < bar["low"]:
            bar["low"] = val
        bar["close"] = val


def _scan_whole_tape_file(
    path: Path,
    bar_seconds: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[int, dict[str, float]]]]:
    latest: dict[str, dict[str, Any]] = {}
    buckets: dict[str, dict[int, dict[str, float]]] = {idx: {} for idx, _ in INDEX_ASSETS}
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if TAPE_TICK_EVENT in line:
                    _add_tape_line(line, bar_seconds, latest, buckets)
    except (OSError, EOFError, zlib.error):
        pass
    return latest, buckets


class _TapeFileFollower:
    def __init__(self, bar_seconds: int) -> None:
        self.bar_seconds = bar_seconds
        self.read_at: tuple[float, int] | None = None
        self._start_over()

    def _start_over(self) -> None:
        self.latest: dict[str, dict[str, Any]] = {}
        self.buckets: dict[str, dict[int, dict[str, float]]] = {idx: {} for idx, _ in INDEX_ASSETS}
        self.unzip = zlib.decompressobj(wbits=31)
        self.offset = 0
        self.last_bytes_read = b""
        self.unfinished_line = b""

    def read_new_bytes(self, path: Path, mtime_and_size: tuple[float, int]) -> None:
        if mtime_and_size == self.read_at:
            return
        try:
            with path.open("rb") as fh:
                fh.seek(self.offset - len(self.last_bytes_read))
                data = fh.read()
                cut_or_replaced = not data.startswith(self.last_bytes_read)
                if cut_or_replaced:
                    self._start_over()
                    fh.seek(0)
                    data = fh.read()
        except OSError:
            return
        self.read_at = mtime_and_size
        new = data[len(self.last_bytes_read) :]
        self.offset += len(new)
        self.last_bytes_read = data[-TAPE_OVERLAP_BYTES:]
        try:
            for i in range(0, len(new), TAPE_CHUNK_BYTES):
                self._add_text(self.unzip.decompress(new[i : i + TAPE_CHUNK_BYTES]))
            is_one_intact_stream = not self.unzip.unused_data
        except zlib.error:
            is_one_intact_stream = False
        if not is_one_intact_stream:
            self.latest, self.buckets = _scan_whole_tape_file(path, self.bar_seconds)
        elif self.unzip.eof:
            self._add_text(b"\n")

    def _add_text(self, text: bytes) -> None:
        event = TAPE_TICK_EVENT.encode()
        *lines, self.unfinished_line = (self.unfinished_line + text).split(b"\n")
        for line in lines:
            if event in line:
                _add_tape_line(line.decode("utf-8", "ignore"), self.bar_seconds, self.latest, self.buckets)


class _TapeFolder:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.files: dict[str, tuple[float, int]] = {}
        self.listed_at_mtime_ns: int | None = None
        self.followers: dict[tuple[str, int], _TapeFileFollower] = {}

    def files_oldest_first(self, tape_dir: Path) -> list[tuple[float, int, str]]:
        to_check = sorted(self.files, key=lambda name: self.files[name][0])[-TAPE_NEWEST_FILES_RECHECKED:]
        folder = tape_dir.stat()
        if folder.st_mtime_ns != self.listed_at_mtime_ns:
            names = [name for name in os.listdir(tape_dir) if name.endswith(".jsonl.gz")]
            to_check += [name for name in names if name not in self.files]
            self.files = {name: self.files.get(name, (0.0, 0)) for name in names}
            could_change_again_at_same_mtime = time.time() - folder.st_mtime <= TAPE_FOLDER_SETTLED_AFTER_S
            self.listed_at_mtime_ns = None if could_change_again_at_same_mtime else folder.st_mtime_ns
        for name in to_check:
            if name not in self.files:
                continue
            try:
                st = os.stat(tape_dir / name)
            except OSError:
                del self.files[name]
                continue
            self.files[name] = (st.st_mtime, st.st_size)
        return sorted(((mtime, size, name) for name, (mtime, size) in self.files.items()), key=lambda x: x[0])


_TAPE_FOLDERS_BY_INODE: dict[tuple[int, int], _TapeFolder] = {}


def _tape_folder(tape_dir: Path) -> _TapeFolder:
    st = tape_dir.stat()
    return _TAPE_FOLDERS_BY_INODE.setdefault((st.st_dev, st.st_ino), _TapeFolder())


def collect_latest_cf_ticks_from_tape(
    tape_dir: Path,
    *,
    max_files: int = 6,
    bar_seconds: int = 60,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    latest: dict[str, dict[str, Any]] = {}
    merged_buckets: dict[str, dict[int, dict[str, float]]] = {idx: {} for idx, _ in INDEX_ASSETS}
    if not tape_dir.exists():
        return latest, {idx: [] for idx, _ in INDEX_ASSETS}
    tape = _tape_folder(tape_dir)
    with tape.lock:
        chosen = [f for f in tape.files_oldest_first(tape_dir) if f[1] > 0][-max_files:]
        previous = tape.followers
        tape.followers = {key: follower for key, follower in previous.items() if key[1] != bar_seconds}
        for mtime, size, name in chosen:
            key = (name, bar_seconds)
            follower = previous.get(key) or _TapeFileFollower(bar_seconds)
            follower.read_new_bytes(tape_dir / name, (mtime, size))
            tape.followers[key] = follower
            for idx, tick in follower.latest.items():
                prev = latest.get(idx)
                if prev is None or tick["ts"] >= prev["ts"]:
                    latest[idx] = dict(tick)
            for idx, bmap in follower.buckets.items():
                dest = merged_buckets[idx]
                for b, bar in bmap.items():
                    cur = dest.get(b)
                    if cur is None:
                        dest[b] = dict(bar)
                    else:
                        cur["high"] = max(cur["high"], bar["high"])
                        cur["low"] = min(cur["low"], bar["low"])
                        cur["close"] = bar["close"]
    bars = {
        idx: [bmap[k] for k in sorted(bmap.keys())]
        for idx, bmap in merged_buckets.items()
    }
    return latest, bars


def collect_log_tail(logs_dir: Path, max_lines_per_source: int = 35) -> list[dict[str, Any]]:
    sources = (
        ("sbe_live", logs_dir / "sbe_live.log"),
        ("sbe", logs_dir / "sbe_shadow.log"),
        ("twin", logs_dir / "twin.log"),
        ("paper", logs_dir / "bot.log"),
        ("demo", logs_dir / "demo.log"),
    )
    entries: list[dict[str, Any]] = []
    for source, path in sources:
        if not path.exists():
            continue
        try:
            size = path.stat().st_size
            read_bytes = min(size, 65536)
            with path.open("rb") as fh:
                if size > read_bytes:
                    fh.seek(size - read_bytes)
                raw = fh.read()
        except OSError:
            continue
        text = raw.replace(b"\x00", b"").decode("utf-8", errors="ignore")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()][-max_lines_per_source:]
        for line in lines:
            level = "info"
            low = line.lower()
            if "err" in low or "fail" in low or "halt" in low or "inconsistent" in low:
                level = "error"
            elif "warn" in low or "cancel" in low:
                level = "warn"
            entries.append({"source": source, "level": level, "text": sanitize_text(line)[:380]})
    return entries[-120:]


DOWNSAMPLED_HEARTBEATS_IN_ONE_ROW_SQL = """
WITH RECURSIVE
step(n) AS MATERIALIZED (SELECT MAX(1, COUNT(*) / ?) FROM sbe_heartbeats),
every_nth(ts) AS (
    SELECT MIN(ts) FROM sbe_heartbeats
    UNION ALL
    SELECT (SELECT ts FROM sbe_heartbeats WHERE ts > every_nth.ts ORDER BY ts LIMIT 1 OFFSET (SELECT n - 1 FROM step))
    FROM every_nth WHERE every_nth.ts IS NOT NULL
)
SELECT json_group_array(json_array(CAST(h.ts AS INTEGER), quote(h.events_per_sec), quote(h.wire_p50_ms),
                                   quote(h.wire_p95_ms), h.books_tracked, h.lp_active_quotes, h.cf_ticks))
FROM (SELECT ts FROM every_nth UNION SELECT MAX(ts) FROM sbe_heartbeats ORDER BY ts) AS kept
CROSS JOIN sbe_heartbeats AS h ON h.ts = kept.ts
"""
_HEARTBEATS_BY_INODE: dict[tuple[int, int], tuple[tuple[Any, ...], dict[str, Any] | None, list[dict[str, Any]]]] = {}


def _collect_heartbeats(sbe_db: Path) -> tuple[float, dict[str, Any] | None, list[dict[str, Any]]]:
    st = sbe_db.stat()
    inode = (st.st_dev, st.st_ino)
    with open_readonly(sbe_db) as db:
        first_last_and_newest = tuple(
            db.one(
                """SELECT (SELECT MIN(ts) FROM sbe_heartbeats), (SELECT MAX(ts) FROM sbe_heartbeats),
                          (SELECT MAX(rowid) FROM sbe_heartbeats)"""
            )
        )
        known = _HEARTBEATS_BY_INODE.get(inode)
        if known is None or known[0] != first_last_and_newest:
            heartbeat: dict[str, Any] | None = None
            last_row = db.one("SELECT * FROM sbe_heartbeats ORDER BY ts DESC LIMIT 1")
            if last_row:
                heartbeat = dict(last_row)
                heartbeat["lp_shield_cancels"] = json.loads(heartbeat.pop("lp_shield_cancels_json", "{}") or "{}")
            points = [
                {
                    "time": ts,
                    "events_per_sec": round(float(events_per_sec), 1),
                    "wire_p50_ms": _float_or_none(p50),
                    "wire_p95_ms": _float_or_none(p95),
                    "books_tracked": books,
                    "lp_active_quotes": quotes,
                    "cf_ticks": cf_ticks,
                }
                for ts, events_per_sec, p50, p95, books, quotes, cf_ticks in json.loads(
                    db.one(DOWNSAMPLED_HEARTBEATS_IN_ONE_ROW_SQL, [HEARTBEAT_CHART_POINTS])[0]
                )
            ]
            known = _HEARTBEATS_BY_INODE[inode] = (first_last_and_newest, heartbeat, points)
    first_ts, last_ts, _ = first_last_and_newest
    uptime_hours = round((float(last_ts) - float(first_ts)) / 3600.0, 2) if first_ts and last_ts else 0.0
    return uptime_hours, known[1], known[2]


def collect_sbe_fast(sbe_db: Path, tape_dir: Path, logs_dir: Path) -> dict[str, Any]:
    now_ts = time.time()
    heartbeat: dict[str, Any] | None = None
    telemetry_series: list[dict[str, Any]] = []
    uptime_hours = 0.0
    if sbe_db.exists():
        uptime_hours, heartbeat, telemetry_series = _collect_heartbeats(sbe_db)
    latest_ticks, recent_bars = collect_latest_cf_ticks_from_tape(tape_dir, max_files=3, bar_seconds=60)
    if sbe_db.exists() and len(latest_ticks) < len(INDEX_ASSETS):
        with open_readonly(sbe_db) as db:
            for idx, _ in INDEX_ASSETS:
                if idx in latest_ticks:
                    continue
                row = db.one(
                    "SELECT ts, spot FROM sbe_crypto_signals WHERE index_id = ? ORDER BY ts DESC LIMIT 1",
                    [idx],
                )
                if row:
                    latest_ticks[idx] = {"index_id": idx, "price": float(row["spot"]), "ts": float(row["ts"])}
    return {
        "ts": now_ts,
        "uptime_hours": uptime_hours,
        "heartbeat": heartbeat,
        "telemetry_series": telemetry_series,
        "cf_latest": latest_ticks,
        "cf_recent_bars": recent_bars,
        "services": collect_systemd_services(),
        "tape": collect_tape_inventory(tape_dir),
        "logs": collect_log_tail(logs_dir),
    }


def _event_cluster_bootstrap_roi(
    trades: list[dict[str, Any]],
    n_boot: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    if not trades:
        return {
            "trades": 0,
            "wins": 0,
            "win_rate": 0.0,
            "events": 0,
            "staked_usd": 0.0,
            "pnl_usd": 0.0,
            "roi_pct": 0.0,
            "ci95_low_pct": None,
            "ci95_high_pct": None,
            "statistically_positive": False,
        }
    wins = sum(1 for t in trades if t["won"])
    staked = sum(t["cost"] for t in trades)
    pnl = sum(t["pnl"] for t in trades)
    roi_pct = (100.0 * pnl / staked) if staked > 0 else 0.0
    by_event: dict[str, list[float]] = {}
    for t in trades:
        ev = t["event_ticker"]
        pair = by_event.get(ev)
        if pair is None:
            by_event[ev] = [t["pnl"], t["cost"]]
        else:
            pair[0] += t["pnl"]
            pair[1] += t["cost"]
    n_events = len(by_event)
    ci_low: float | None = None
    ci_high: float | None = None
    if n_events >= 3 and staked > 0:
        ev_pnl = np.array([v[0] for v in by_event.values()], dtype=float)
        ev_cost = np.array([v[1] for v in by_event.values()], dtype=float)
        rng = np.random.default_rng(seed)
        idx = rng.integers(0, n_events, size=(n_boot, n_events))
        boot_pnl = ev_pnl[idx].sum(axis=1)
        boot_cost = np.maximum(ev_cost[idx].sum(axis=1), 1e-9)
        boot_roi = 100.0 * boot_pnl / boot_cost
        lo, hi = np.percentile(boot_roi, [2.5, 97.5])
        ci_low = round(float(lo), 2)
        ci_high = round(float(hi), 2)
    return {
        "trades": len(trades),
        "wins": wins,
        "win_rate": round(100.0 * wins / len(trades), 1),
        "events": n_events,
        "staked_usd": round(staked, 2),
        "pnl_usd": round(pnl, 2),
        "roi_pct": round(roi_pct, 2),
        "ci95_low_pct": ci_low,
        "ci95_high_pct": ci_high,
        "statistically_positive": bool(ci_low is not None and ci_low > 0.0),
    }


def _evaluate_crypto_cohort(
    rows: list[dict[str, Any]],
    market_meta: dict[str, dict[str, Any]],
    *,
    min_ts: float,
    is_counterfactual: int,
) -> dict[str, Any]:
    seen_tickers: set[str] = set()
    trades: list[dict[str, Any]] = []
    for r in rows:
        if int(r["is_counterfactual"]) != is_counterfactual:
            continue
        if float(r["fill_ts"]) < min_ts:
            continue
        ticker = r["ticker"]
        if ticker in seen_tickers:
            continue
        meta = market_meta.get(ticker)
        if not meta or meta.get("result") not in ("yes", "no"):
            continue
        seen_tickers.add(ticker)
        side = str(r["side"]).lower()
        price = float(r["price"])
        contracts = float(r["contracts"])
        cost = price * contracts
        won = meta["result"] == side
        payout = contracts if won else 0.0
        pnl = payout - cost
        asset = "BTC" if "BTC" in ticker else "ETH" if "ETH" in ticker else "SOL" if "SOL" in ticker else "OTHER"
        trades.append(
            {
                "fill_ts": float(r["fill_ts"]),
                "ticker": ticker,
                "event_ticker": r["event_ticker"],
                "asset": asset,
                "side": side,
                "price": price,
                "contracts": contracts,
                "cost": cost,
                "pnl": pnl,
                "won": won,
                "cancel_reason": r["cancel_reason"],
            }
        )
    trades.sort(key=lambda t: t["fill_ts"])
    summary = _event_cluster_bootstrap_roi(trades)
    by_asset = {
        asset: _event_cluster_bootstrap_roi([t for t in trades if t["asset"] == asset])
        for asset in ("BTC", "ETH", "SOL")
    }
    by_side = {
        side: _event_cluster_bootstrap_roi([t for t in trades if t["side"] == side])
        for side in ("yes", "no")
    }
    cum = 0.0
    curve: list[dict[str, Any]] = []
    by_ts: dict[int, float] = {}
    for t in trades:
        cum += t["pnl"]
        by_ts[int(t["fill_ts"])] = round(cum, 2)
    for ts in sorted(by_ts.keys()):
        curve.append({"time": ts, "value": by_ts[ts]})
    return {
        "summary": summary,
        "by_asset": by_asset,
        "by_side": by_side,
        "pnl_curve": curve,
    }


def _mark_lp_fill_mtm(fill: dict[str, Any], meta: dict[str, Any] | None) -> tuple[float, float | None, str]:
    side = str(fill["side"]).lower()
    price = float(fill["price"])
    contracts = float(fill["contracts"])
    mark_yes: float | None = None
    source = "fill_mid"
    if meta:
        res = meta.get("result")
        if res in ("yes", "no"):
            mark_yes = 1.0 if res == "yes" else 0.0
            source = f"settled:{res}"
        else:
            yb = meta.get("yes_bid")
            ya = meta.get("yes_ask")
            if yb is not None and ya is not None and 0.0 <= yb <= ya <= 1.0 and (ya - yb) <= 0.15:
                mark_yes = 0.5 * (yb + ya)
                source = "live_mid"
            elif meta.get("last_price") is not None:
                mark_yes = float(meta["last_price"])
                source = "last_price"
    if mark_yes is None and fill.get("mid_at_fill") is not None:
        mark_yes = float(fill["mid_at_fill"])
    if mark_yes is None:
        return 0.0, None, "cost"
    mark_side = mark_yes if side == "yes" else (1.0 - mark_yes)
    mtm = (mark_side - price) * contracts
    return round(mtm, 2), round(mark_side, 4), source


def collect_sbe_engines(
    sbe_db: Path,
    tape_dir: Path,
    market_cache: MarketMetaCache,
) -> dict[str, Any]:
    if not sbe_db.exists():
        return {"available": False}
    with open_readonly(sbe_db) as db:
        hb_bounds = db.one("SELECT MIN(ts) AS t0, MAX(ts) AS t1 FROM sbe_heartbeats")
        uptime_hours = (
            round((float(hb_bounds["t1"]) - float(hb_bounds["t0"])) / 3600.0, 2)
            if hb_bounds and hb_bounds["t0"] and hb_bounds["t1"]
            else 0.0
        )

        lp_accrual_rows = db.query(
            "SELECT CAST(ts / 300 AS INTEGER) * 300 AS bucket, SUM(delta_usd) AS d FROM sbe_lp_accruals GROUP BY bucket ORDER BY bucket ASC"
        )
        lp_market_rows = db.query(
            """SELECT ticker, SUM(delta_usd) AS accrued_usd, MAX(ts) AS last_ts,
                      MAX(active_quotes) AS max_quotes
               FROM sbe_lp_accruals
               GROUP BY ticker
               ORDER BY accrued_usd DESC"""
        )
        lp_quote_rows = db.query(
            """SELECT client_order_id, ticker, family, side, price, contracts, closing,
                      initial_queue, reward_day, placed_ts, closed_ts, status, cancel_reason
               FROM sbe_lp_quotes
               ORDER BY placed_ts DESC"""
        )
        lp_fill_rows = [dict(r) for r in db.query("SELECT * FROM sbe_lp_fills ORDER BY fill_ts ASC")]
        lp_cancel_rows = db.query(
            """SELECT COALESCE(cancel_reason, status) AS reason, COUNT(*) AS n
               FROM sbe_lp_quotes
               WHERE status IN ('cancelled', 'requoted')
               GROUP BY reason
               ORDER BY n DESC"""
        )

        rfq_summary_row = db.one(
            """SELECT COUNT(*) AS evaluated,
                      SUM(should_quote) AS quoted,
                      AVG(leg_count) AS avg_legs
               FROM sbe_rfq_signals"""
        )
        rfq_leg_rows = db.query(
            """SELECT leg_count, COUNT(*) AS evaluated, SUM(should_quote) AS quoted
               FROM sbe_rfq_signals
               GROUP BY leg_count
               ORDER BY leg_count ASC"""
        )
        rfq_spread_rows = db.query(
            """SELECT ROUND(1.0 - yes_bid - no_bid, 2) AS spread, COUNT(*) AS n
               FROM sbe_rfq_signals
               WHERE should_quote = 1 AND yes_bid > 0 AND no_bid > 0
               GROUP BY spread
               ORDER BY spread ASC"""
        )
        rfq_reject_rows = db.query(
            """SELECT reject_reasons, COUNT(*) AS n
               FROM sbe_rfq_signals
               WHERE should_quote = 0
               GROUP BY reject_reasons
               ORDER BY n DESC
               LIMIT 10"""
        )
        rfq_recent_rows = db.query(
            """SELECT rfq_id, ts, market_ticker, collection_ticker, leg_count, allowed_leg_misses,
                      contracts, target_cost, p_low, p_mid, p_high, yes_bid, no_bid, should_quote, reject_reasons
               FROM sbe_rfq_signals
               ORDER BY ts DESC
               LIMIT 40"""
        )
        hb_rfq_totals = db.one(
            """SELECT MAX(rfqs_seen) AS session_seen,
                      MAX(rfqs_independent) AS session_indep,
                      MAX(rfqs_quoted) AS session_quoted
               FROM sbe_heartbeats
               WHERE ts >= (SELECT COALESCE(MAX(ts), 0) - 3600 FROM sbe_heartbeats)"""
        )
        has_rfq_outcomes = (
            db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sbe_rfq_outcomes'")
            is not None
        )
        rfq_outcome_rows = (
            db.query(
                """SELECT rfq_ts, status, would_win, gap, winner_margin, our_margin
                   FROM sbe_rfq_outcomes
                   WHERE rfq_ts >= ?""",
                [POST_DEPTH_GUARD_TS],
            )
            if has_rfq_outcomes
            else []
        )

        crypto_fill_rows = [dict(r) for r in db.query("SELECT * FROM sbe_crypto_fills ORDER BY fill_ts ASC")]
        crypto_signal_rows = db.query(
            """SELECT id, ts, ticker, event_ticker, index_id, spot, strike, tau_sec,
                      realized_vol, implied_vol, fair_prob, market_bid, market_ask, edge,
                      side, delta_cancel_usd, status, cancel_reason
               FROM sbe_crypto_signals
               ORDER BY ts DESC
               LIMIT 60"""
        )
        crypto_spot_rows = db.query(
            """SELECT index_id, CAST(ts / 300 AS INTEGER) * 300 AS bucket,
                      MIN(spot) AS low, MAX(spot) AS high,
                      AVG(spot) AS avg_spot,
                      AVG(implied_vol) AS avg_iv, AVG(realized_vol) AS avg_rv,
                      COUNT(*) AS sig_count
               FROM sbe_crypto_signals
               GROUP BY index_id, bucket
               ORDER BY bucket ASC"""
        )
        crypto_spot_ordered = db.query(
            """SELECT index_id, ts, spot
               FROM sbe_crypto_signals
               ORDER BY ts ASC"""
        )
        crypto_status_rows = db.query(
            "SELECT status, COUNT(*) AS n FROM sbe_crypto_signals GROUP BY status"
        )

        weather_latest_date_row = db.one("SELECT MAX(target_date) AS d FROM sbe_weather_signals")
        latest_w_date = weather_latest_date_row["d"] if weather_latest_date_row else None
        weather_city_rows = db.query(
            """SELECT icao, target_date,
                      MAX(ts) AS last_ts,
                      MAX(observed_max_f) AS observed_max_f,
                      MAX(forecast_rem_max_f) AS forecast_rem_max_f,
                      COUNT(DISTINCT CASE WHEN hard_state = 'dead' THEN ticker END) AS dead_tickers,
                      COUNT(DISTINCT CASE WHEN hard_state = 'locked' THEN ticker END) AS locked_tickers,
                      COUNT(DISTINCT CASE WHEN hard_state = 'open' THEN ticker END) AS open_tickers,
                      MAX(ABS(edge)) AS max_abs_edge
               FROM sbe_weather_signals
               WHERE target_date = ?
               GROUP BY icao, target_date
               ORDER BY icao ASC""",
            [latest_w_date or ""],
        )
        weather_recent_rows = db.query(
            """SELECT ts, ticker, event_ticker, icao, target_date, observed_max_f, forecast_rem_max_f,
                      hard_state, fair_prob, market_bid, market_ask, edge,
                      recommended_side, recommended_price, is_favorite_maker
               FROM sbe_weather_signals
               WHERE id IN (
                   SELECT MAX(id) FROM sbe_weather_signals
                   WHERE target_date = ?
                   GROUP BY ticker
               )
               ORDER BY ABS(edge) DESC
               LIMIT 45""",
            [latest_w_date or ""],
        )
        weather_eval_rows = db.query(
            """SELECT ticker, target_date, hard_state, fair_prob, market_bid, market_ask,
                      recommended_side, recommended_price, is_favorite_maker
               FROM sbe_weather_signals
               WHERE id IN (
                   SELECT MAX(id) FROM sbe_weather_signals GROUP BY ticker
               )"""
        )

    all_resolve_tickers = sorted(
        {r["ticker"] for r in lp_fill_rows}
        | {r["ticker"] for r in crypto_fill_rows}
        | {r["ticker"] for r in weather_eval_rows}
    )
    market_meta = market_cache.resolve(all_resolve_tickers)

    real_lp_cids = {r["client_order_id"] for r in lp_fill_rows if int(r["is_counterfactual"]) == 0}
    real_lp_fills: list[dict[str, Any]] = []
    ghost_lp_fills: list[dict[str, Any]] = []
    for f in lp_fill_rows:
        is_cf = int(f["is_counterfactual"]) == 1
        if is_cf and f["client_order_id"] in real_lp_cids:
            continue
        meta = market_meta.get(f["ticker"])
        mtm, mark_side, mark_src = _mark_lp_fill_mtm(f, meta)
        enriched = {
            "id": f["id"],
            "client_order_id": f["client_order_id"],
            "ticker": f["ticker"],
            "side": f["side"],
            "price": round(float(f["price"]), 4),
            "contracts": float(f["contracts"]),
            "notional": round(float(f["price"]) * float(f["contracts"]), 2),
            "fill_ts": float(f["fill_ts"]),
            "mark_side": mark_side,
            "mark_source": mark_src,
            "mtm_usd": mtm,
            "is_counterfactual": is_cf,
            "shield_reason": f["shield_reason"],
        }
        if is_cf:
            ghost_lp_fills.append(enriched)
        else:
            real_lp_fills.append(enriched)

    lp_total_accrued = sum(float(r["accrued_usd"] or 0.0) for r in lp_market_rows)
    lp_payable_mkts = [r for r in lp_market_rows if float(r["accrued_usd"] or 0.0) >= MIN_PAYOUT_USD]
    lp_payable_usd = sum(float(r["accrued_usd"] or 0.0) for r in lp_payable_mkts)
    lp_real_mtm = sum(f["mtm_usd"] for f in real_lp_fills)
    lp_real_notional = sum(f["notional"] for f in real_lp_fills)
    lp_ghost_mtm = sum(f["mtm_usd"] for f in ghost_lp_fills)
    lp_ghost_notional = sum(f["notional"] for f in ghost_lp_fills)

    fill_mtm_by_bucket: dict[int, float] = collections.defaultdict(float)
    for f in real_lp_fills:
        fill_mtm_by_bucket[int(f["fill_ts"] // 300) * 300] += f["mtm_usd"]
    all_buckets = sorted({int(r["bucket"]) for r in lp_accrual_rows} | set(fill_mtm_by_bucket.keys()))
    acc_by_bucket = {int(r["bucket"]): float(r["d"] or 0.0) for r in lp_accrual_rows}
    cum_acc = 0.0
    cum_mtm = 0.0
    lp_curve: list[dict[str, Any]] = []
    for b in all_buckets:
        cum_acc += acc_by_bucket.get(b, 0.0)
        cum_mtm += fill_mtm_by_bucket.get(b, 0.0)
        lp_curve.append(
            {
                "time": b,
                "accrued_est": round(cum_acc, 4),
                "fill_mtm": round(cum_mtm, 2),
                "net_est": round(cum_acc + cum_mtm, 2),
            }
        )

    latest_session_ts = max((float(r["placed_ts"]) for r in lp_quote_rows), default=0.0)
    active_lp_quotes = [
        {
            "client_order_id": r["client_order_id"],
            "ticker": r["ticker"],
            "family": r["family"],
            "side": r["side"],
            "price": round(float(r["price"]), 4),
            "contracts": float(r["contracts"]),
            "at_risk": 0.0 if r["closing"] else round(float(r["price"]) * float(r["contracts"]), 2),
            "closing": bool(r["closing"]),
            "initial_queue": round(float(r["initial_queue"]), 1),
            "reward_day": round(float(r["reward_day"]), 2),
            "placed_ts": float(r["placed_ts"]),
        }
        for r in lp_quote_rows
        if r["status"] == "resting" and (latest_session_ts - float(r["placed_ts"])) < 86400
    ][:30]
    active_lp_tickers = {q["ticker"] for q in active_lp_quotes}
    lp_markets_board = [
        {
            "ticker": r["ticker"],
            "accrued_usd": round(float(r["accrued_usd"] or 0.0), 4),
            "pct_of_floor": round(min(100.0, 100.0 * float(r["accrued_usd"] or 0.0) / MIN_PAYOUT_USD), 1),
            "payable": float(r["accrued_usd"] or 0.0) >= MIN_PAYOUT_USD,
            "active": r["ticker"] in active_lp_tickers,
            "last_ts": float(r["last_ts"] or 0.0),
        }
        for r in lp_market_rows[:60]
    ]

    engine1 = {
        "provenance": "ESTIMATE",
        "uptime_hours": uptime_hours,
        "total_accrued_est_usd": round(lp_total_accrued, 2),
        "pace_est_usd_day": round(lp_total_accrued / max(uptime_hours / 24.0, 1e-4), 2) if uptime_hours > 0 else 0.0,
        "payable_markets_count": len(lp_payable_mkts),
        "total_markets_count": len(lp_market_rows),
        "payable_subtotal_est_usd": round(lp_payable_usd, 2),
        "real_fills_count": len(real_lp_fills),
        "real_fills_notional_usd": round(lp_real_notional, 2),
        "real_fills_mtm_usd": round(lp_real_mtm, 2),
        "net_payable_only_est_usd": round(lp_payable_usd + lp_real_mtm, 2),
        "net_all_in_est_usd": round(lp_total_accrued + lp_real_mtm, 2),
        "counterfactual_saves_count": len(ghost_lp_fills),
        "counterfactual_notional_usd": round(lp_ghost_notional, 2),
        "counterfactual_mtm_avoided_usd": round(lp_ghost_mtm, 2),
        "curve": _downsample(lp_curve, max_points=360),
        "markets": lp_markets_board,
        "active_quotes": active_lp_quotes,
        "fills": sorted(real_lp_fills + ghost_lp_fills, key=lambda x: -x["fill_ts"])[:40],
        "shield_cancels": [{"reason": r["reason"], "count": int(r["n"])} for r in lp_cancel_rows[:12]],
    }

    rfq_eval = int(rfq_summary_row["evaluated"] or 0) if rfq_summary_row else 0
    rfq_quoted = int(rfq_summary_row["quoted"] or 0) if rfq_summary_row else 0
    engine2 = {
        "provenance": "SHADOW_SIM",
        "readiness_stage": "Ready for Demo Execution Gate (counterparty acceptance rate requires real Demo quoting)",
        "dedup_evaluated": rfq_eval,
        "dedup_quoted": rfq_quoted,
        "quoteable_pct": round(100.0 * rfq_quoted / max(1, rfq_eval), 1),
        "avg_legs": round(float(rfq_summary_row["avg_legs"] or 0.0), 2) if rfq_summary_row else 0.0,
        "session_seen": int(hb_rfq_totals["session_seen"] or 0) if hb_rfq_totals else 0,
        "session_independent": int(hb_rfq_totals["session_indep"] or 0) if hb_rfq_totals else 0,
        "session_quoted": int(hb_rfq_totals["session_quoted"] or 0) if hb_rfq_totals else 0,
        "by_leg_count": [
            {"legs": int(r["leg_count"]), "evaluated": int(r["evaluated"]), "quoted": int(r["quoted"] or 0)}
            for r in rfq_leg_rows
        ],
        "spread_histogram": [
            {"spread_cents": round(float(r["spread"]) * 100.0, 1), "count": int(r["n"])}
            for r in rfq_spread_rows
            if r["spread"] is not None and 0.0 <= float(r["spread"]) <= 0.40
        ],
        "reject_reasons": [
            {"reason": str(r["reject_reasons"]), "count": int(r["n"])}
            for r in rfq_reject_rows
        ],
        "recent": [
            {
                "rfq_id": r["rfq_id"][:12],
                "ts": float(r["ts"]),
                "collection": r["collection_ticker"],
                "leg_count": int(r["leg_count"]),
                "allowed_misses": int(r["allowed_leg_misses"]),
                "contracts": int(r["contracts"]),
                "target_cost": _float_or_none(r["target_cost"]),
                "p_mid": round(float(r["p_mid"]), 4),
                "yes_bid": round(float(r["yes_bid"]), 4),
                "no_bid": round(float(r["no_bid"]), 4),
                "spread": round(max(0.0, 1.0 - float(r["yes_bid"]) - float(r["no_bid"])), 4)
                if float(r["yes_bid"]) > 0 and float(r["no_bid"]) > 0
                else None,
                "should_quote": bool(r["should_quote"]),
                "reject_reasons": r["reject_reasons"],
            }
            for r in rfq_recent_rows
        ],
    }

    def _summarize_rfq_outcomes(rows: list[sqlite3.Row]) -> dict[str, Any]:
        counts: collections.Counter[str] = collections.Counter(str(r["status"]) for r in rows)
        traded = [r for r in rows if r["status"] == "traded"]
        wins = sum(1 for r in traded if r["would_win"] == 1)
        ties = sum(1 for r in traded if r["would_win"] == 2)
        losses = sum(1 for r in traded if r["would_win"] == 0)
        winner_margins = [float(r["winner_margin"]) * 100.0 for r in traded if r["winner_margin"] is not None]
        our_margins = [float(r["our_margin"]) * 100.0 for r in traded if r["our_margin"] is not None]
        gaps = [float(r["gap"]) * 100.0 for r in traded if r["gap"] is not None]
        return {
            "checked": len(rows) - counts["error"],
            "traded": len(traded),
            "no_trade": counts["no_trade"],
            "ambiguous": counts["ambiguous"],
            "errors": counts["error"],
            "would_win": wins,
            "ties": ties,
            "would_lose": losses,
            "win_pct": round(100.0 * wins / len(traded), 1) if traded else None,
            "median_winner_margin_cents": round(statistics.median(winner_margins), 1) if winner_margins else None,
            "median_our_margin_cents": round(statistics.median(our_margins), 1) if our_margins else None,
            "median_gap_cents": round(statistics.median(gaps), 1) if gaps else None,
        }

    engine2["outcomes"] = {
        "after_filter": _summarize_rfq_outcomes(
            [r for r in rfq_outcome_rows if float(r["rfq_ts"]) >= POST_SAME_WINDOW_TS]
        ),
        "all": _summarize_rfq_outcomes(rfq_outcome_rows),
    }

    candles_by_index: dict[str, dict[int, dict[str, float]]] = {idx: {} for idx, _ in INDEX_ASSETS}
    for r in crypto_spot_ordered:
        idx = r["index_id"]
        if idx not in candles_by_index:
            continue
        b = int(float(r["ts"]) // 300) * 300
        val = float(r["spot"])
        bar = candles_by_index[idx].get(b)
        if bar is None:
            candles_by_index[idx][b] = {"time": b, "open": val, "high": val, "low": val, "close": val}
        else:
            if val > bar["high"]:
                bar["high"] = val
            if val < bar["low"]:
                bar["low"] = val
            bar["close"] = val
    _, tape_bars = collect_latest_cf_ticks_from_tape(tape_dir, max_files=8, bar_seconds=300)
    for idx, tbars in tape_bars.items():
        target = candles_by_index.setdefault(idx, {})
        for tb in tbars:
            b = int(tb["time"])
            cur = target.get(b)
            if cur is None:
                target[b] = dict(tb)
            else:
                cur["high"] = max(cur["high"], tb["high"])
                cur["low"] = min(cur["low"], tb["low"])
                cur["close"] = tb["close"]
    vol_series: dict[str, list[dict[str, Any]]] = {idx: [] for idx, _ in INDEX_ASSETS}
    for r in crypto_spot_rows:
        idx = r["index_id"]
        if idx in vol_series and r["avg_iv"] is not None and r["avg_rv"] is not None:
            vol_series[idx].append(
                {
                    "time": int(r["bucket"]),
                    "iv": round(100.0 * float(r["avg_iv"]), 1),
                    "rv": round(100.0 * float(r["avg_rv"]), 1),
                    "spread": round(100.0 * (float(r["avg_iv"]) - float(r["avg_rv"])), 1),
                }
            )

    cohorts = {
        "post_queue_ahead": {
            "label": "Strict Post-Queue-Ahead (since 2026-12-05 03:54 EST)",
            "min_ts": POST_QUEUE_AHEAD_TS,
            "shielded": _evaluate_crypto_cohort(
                crypto_fill_rows, market_meta, min_ts=POST_QUEUE_AHEAD_TS, is_counterfactual=0
            ),
            "ghost": _evaluate_crypto_cohort(
                crypto_fill_rows, market_meta, min_ts=POST_QUEUE_AHEAD_TS, is_counterfactual=1
            ),
        },
        "post_adverse_only": {
            "label": "All Post-Adverse-Only Shield (since 2026-12-04 15:55 EST)",
            "min_ts": POST_ADVERSE_ONLY_TS,
            "shielded": _evaluate_crypto_cohort(
                crypto_fill_rows, market_meta, min_ts=POST_ADVERSE_ONLY_TS, is_counterfactual=0
            ),
            "ghost": _evaluate_crypto_cohort(
                crypto_fill_rows, market_meta, min_ts=POST_ADVERSE_ONLY_TS, is_counterfactual=1
            ),
        },
    }
    recent_crypto_fills: list[dict[str, Any]] = []
    for r in reversed(crypto_fill_rows[-80:]):
        meta = market_meta.get(r["ticker"])
        res = meta.get("result") if meta else ""
        won = (res == str(r["side"]).lower()) if res in ("yes", "no") else None
        price = float(r["price"])
        contracts = float(r["contracts"])
        pnl = round((contracts - price * contracts) if won else (-price * contracts), 2) if won is not None else None
        recent_crypto_fills.append(
            {
                "fill_ts": float(r["fill_ts"]),
                "ticker": r["ticker"],
                "event_ticker": r["event_ticker"],
                "side": r["side"],
                "price": round(price, 4),
                "contracts": contracts,
                "is_counterfactual": bool(r["is_counterfactual"]),
                "cancel_reason": r["cancel_reason"],
                "result": res or "open",
                "won": won,
                "pnl": pnl,
            }
        )

    engine3 = {
        "provenance": "SHADOW_SIM",
        "maker_fee_assumption": "0% maker fee (strict 1-per-ticker deduplication)",
        "signal_status_counts": {r["status"]: int(r["n"]) for r in crypto_status_rows},
        "candles": {
            idx: [bmap[k] for k in sorted(bmap.keys())][-360:]
            for idx, bmap in candles_by_index.items()
        },
        "vol_series": {idx: _downsample(vals, max_points=240) for idx, vals in vol_series.items()},
        "cohorts": cohorts,
        "recent_signals": [
            {
                "ts": float(r["ts"]),
                "ticker": r["ticker"],
                "index_id": r["index_id"],
                "spot": round(float(r["spot"]), 2),
                "strike": round(float(r["strike"]), 2),
                "tau_min": round(float(r["tau_sec"]) / 60.0, 1),
                "iv_pct": round(100.0 * float(r["implied_vol"]), 1) if r["implied_vol"] is not None else None,
                "rv_pct": round(100.0 * float(r["realized_vol"]), 1) if r["realized_vol"] is not None else None,
                "fair_prob": round(float(r["fair_prob"]), 4),
                "market_bid": round(float(r["market_bid"]), 4),
                "market_ask": round(float(r["market_ask"]), 4),
                "edge": round(float(r["edge"]), 4),
                "side": r["side"],
                "delta_cancel_usd": round(float(r["delta_cancel_usd"]), 2),
                "status": r["status"],
                "cancel_reason": r["cancel_reason"],
            }
            for r in crypto_signal_rows[:40]
        ],
        "recent_fills": recent_crypto_fills[:40],
    }

    w_stats: dict[str, dict[str, float]] = {
        state: {"settled": 0, "wins": 0, "staked": 0.0, "pnl": 0.0}
        for state in ("dead", "locked", "open", "favorite_maker")
    }
    for r in weather_eval_rows:
        meta = market_meta.get(r["ticker"])
        if not meta or meta.get("result") not in ("yes", "no"):
            continue
        rec_side = str(r["recommended_side"] or "").lower()
        rec_price = _float_or_none(r["recommended_price"])
        if rec_side not in ("yes", "no") or rec_price is None or rec_price <= 0 or rec_price >= 1:
            continue
        won = meta["result"] == rec_side
        pnl = (1.0 - rec_price) if won else (-rec_price)
        state = str(r["hard_state"])
        if state in w_stats:
            w_stats[state]["settled"] += 1
            w_stats[state]["wins"] += 1 if won else 0
            w_stats[state]["staked"] += rec_price
            w_stats[state]["pnl"] += pnl
        if int(r["is_favorite_maker"] or 0) == 1:
            w_stats["favorite_maker"]["settled"] += 1
            w_stats["favorite_maker"]["wins"] += 1 if won else 0
            w_stats["favorite_maker"]["staked"] += rec_price
            w_stats["favorite_maker"]["pnl"] += pnl

    weather_accuracy = {
        k: {
            "settled": int(v["settled"]),
            "wins": int(v["wins"]),
            "win_rate": round(100.0 * v["wins"] / v["settled"], 1) if v["settled"] else None,
            "roi_pct": round(100.0 * v["pnl"] / v["staked"], 2) if v["staked"] > 0 else None,
        }
        for k, v in w_stats.items()
    }
    engine4 = {
        "provenance": "SHADOW_SIM",
        "target_date": latest_w_date,
        "accuracy": weather_accuracy,
        "cities": [
            {
                "icao": r["icao"],
                "target_date": r["target_date"],
                "last_ts": float(r["last_ts"]),
                "observed_max_f": _float_or_none(r["observed_max_f"]),
                "forecast_rem_max_f": _float_or_none(r["forecast_rem_max_f"]),
                "dead_tickers": int(r["dead_tickers"] or 0),
                "locked_tickers": int(r["locked_tickers"] or 0),
                "open_tickers": int(r["open_tickers"] or 0),
                "max_abs_edge": round(float(r["max_abs_edge"] or 0.0), 3),
            }
            for r in weather_city_rows
        ],
        "signals": [
            {
                "ts": float(r["ts"]),
                "ticker": r["ticker"],
                "icao": r["icao"],
                "target_date": r["target_date"],
                "observed_max_f": _float_or_none(r["observed_max_f"]),
                "forecast_rem_max_f": _float_or_none(r["forecast_rem_max_f"]),
                "hard_state": r["hard_state"],
                "fair_prob": round(float(r["fair_prob"]), 3),
                "market_bid": round(float(r["market_bid"]), 3),
                "market_ask": round(float(r["market_ask"]), 3),
                "edge": round(float(r["edge"]), 3),
                "recommended_side": r["recommended_side"],
                "recommended_price": _float_or_none(r["recommended_price"]),
                "is_favorite_maker": bool(r["is_favorite_maker"]),
                "result": (market_meta.get(r["ticker"]) or {}).get("result") or "open",
            }
            for r in weather_recent_rows
        ],
    }

    return {
        "available": True,
        "uptime_hours": uptime_hours,
        "engine1_lip": engine1,
        "engine2_rfq": engine2,
        "engine3_crypto": engine3,
        "engine4_weather": engine4,
    }


def _readonly_positions(db: ReadOnlySQLite, mode: str) -> list[dict[str, Any]]:
    rows = db.query(
        """SELECT f.ticker, m.event_ticker, f.side, f.price, f.contracts, f.fee,
                  m.status, m.result, m.settlement_value, m.title, m.yes_sub_title, m.close_ts
           FROM fills f
           JOIN orders o ON o.client_order_id = f.client_order_id
           LEFT JOIN markets m ON m.ticker = f.ticker
           WHERE o.mode = ?
           ORDER BY f.ts, f.rowid""",
        [mode],
    )
    lots: dict[str, dict[str, Any]] = {}
    for r in rows:
        t = r["ticker"]
        rec = lots.get(t)
        if rec is None:
            rec = {
                "ticker": t,
                "event_ticker": r["event_ticker"] or "",
                "title": r["title"] or t,
                "sub": r["yes_sub_title"] or "",
                "close_ts": r["close_ts"],
                "status": r["status"] or "",
                "result": r["result"] or "",
                "settlement_value": _float_or_none(r["settlement_value"]),
                "yes": [0.0, 0.0],
                "no": [0.0, 0.0],
                "paired_gain": 0.0,
            }
            lots[t] = rec
        side = str(r["side"]).lower()
        other = "no" if side == "yes" else "yes"
        c = float(r["contracts"])
        cost = float(r["price"]) * c + float(r["fee"] or 0.0)
        pair = min(c, rec[other][0])
        if pair > 0:
            other_avg = rec[other][1] / rec[other][0]
            this_avg = cost / c
            rec["paired_gain"] += pair * (1.0 - other_avg - this_avg)
            rec[other][0] -= pair
            rec[other][1] -= pair * other_avg
            c -= pair
            cost -= pair * this_avg
        if c > 1e-9:
            rec[side][0] += c
            rec[side][1] += cost

    out: list[dict[str, Any]] = []
    for rec in lots.values():
        if rec["yes"][0] >= rec["no"][0]:
            side, contracts, cost = "yes", rec["yes"][0], rec["yes"][1]
        else:
            side, contracts, cost = "no", rec["no"][0], rec["no"][1]
        settled = rec["status"] == "finalized" and rec["result"] in ("yes", "no", "scalar")
        payout = 0.0
        if settled:
            if rec["result"] == "scalar" and rec["settlement_value"] is not None:
                sv = rec["settlement_value"]
                payout = contracts * (sv if side == "yes" else 1.0 - sv)
            elif rec["result"] == side:
                payout = contracts
        out.append(
            {
                "ticker": rec["ticker"],
                "event_ticker": rec["event_ticker"],
                "title": rec["title"],
                "sub": rec["sub"],
                "close_ts": rec["close_ts"],
                "side": side,
                "contracts": round(contracts, 2),
                "cost": round(cost, 4),
                "paired_gain": round(rec["paired_gain"], 4),
                "settled": settled,
                "status": rec["status"],
                "result": rec["result"],
                "settlement_value": rec["settlement_value"],
                "payout": round(payout, 4),
            }
        )
    return out


def _readonly_mark_value(db: ReadOnlySQLite, pos: dict[str, Any]) -> tuple[float, bool]:
    if pos["result"] in ("yes", "no", "scalar"):
        if pos["result"] == "scalar" and pos["settlement_value"] is not None:
            sv = pos["settlement_value"]
            return round(pos["contracts"] * (sv if pos["side"] == "yes" else 1.0 - sv), 2), True
        return round(pos["contracts"] if pos["result"] == pos["side"] else 0.0, 2), True
    snap = db.one(
        "SELECT yes_bid, yes_ask FROM snapshots WHERE ticker = ? ORDER BY ts DESC LIMIT 1",
        [pos["ticker"]],
    )
    if snap and snap["yes_bid"] is not None and snap["yes_ask"] is not None:
        yb, ya = float(snap["yes_bid"]), float(snap["yes_ask"])
        if 0.0 <= yb <= ya <= 1.0 and (ya - yb) <= 0.10:
            mid = 0.5 * (yb + ya)
            px = mid if pos["side"] == "yes" else (1.0 - mid)
            return round(pos["contracts"] * px, 2), True
    return round(pos["cost"], 2), False


def _readonly_rewards_by_program(db: ReadOnlySQLite, mode: str) -> dict[str, Any]:
    periods: dict[str, list[tuple[int, int]]] = {}
    for p in db.query("SELECT ticker, start_ts, end_ts FROM lp_programs WHERE mode = ? ORDER BY start_ts", [mode]):
        if p["end_ts"] is not None:
            periods.setdefault(p["ticker"], []).append((int(p["start_ts"]), int(p["end_ts"])))
    totals: dict[tuple[str, int, int], float] = {}
    untracked = 0.0
    accruals = db.query("SELECT ticker, ts, usd FROM lp_accruals WHERE mode = ?", [mode])
    matched = match_accruals_to_periods(periods, [a["ticker"] for a in accruals], [int(a["ts"]) for a in accruals])
    for a, period in zip(accruals, matched):
        usd = float(a["usd"] or 0.0)
        if period is None:
            untracked += usd
        else:
            key = (a["ticker"], period[0], period[1])
            totals[key] = totals.get(key, 0.0) + usd
    now_ts = time.time()
    ended = {k: v for k, v in totals.items() if k[2] < now_ts}
    running = {k: v for k, v in totals.items() if k[2] >= now_ts}
    return {
        "payable_ended": round(sum(v for v in ended.values() if v >= MIN_PAYOUT_USD), 2),
        "forfeited_ended": round(sum(v for v in ended.values() if v < MIN_PAYOUT_USD), 2),
        "running_at_or_above_floor": round(sum(v for v in running.values() if v >= MIN_PAYOUT_USD), 2),
        "running_below_floor": round(sum(v for v in running.values() if v < MIN_PAYOUT_USD), 2),
        "programs_ended": len(ended),
        "programs_ended_paying": sum(1 for v in ended.values() if v >= MIN_PAYOUT_USD),
        "programs_running": len(running),
        "programs_running_paying": sum(1 for v in running.values() if v >= MIN_PAYOUT_USD),
        "untracked": round(untracked, 2),
    }


def _readonly_forecaster_summary(db: ReadOnlySQLite, mode: str) -> dict[str, Any] | None:
    runs = db.one("SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd), 0) AS c FROM forecast_runs")
    if not runs or int(runs["n"] or 0) == 0:
        return None
    resolved_rows = db.query(
        """SELECT d.event_ticker, d.mid, d.p_model, d.p_final, m.result
           FROM decisions d JOIN markets m ON m.ticker = d.ticker
           WHERE d.mode = ? AND d.kind = 'forecast' AND d.p_model IS NOT NULL AND d.mid IS NOT NULL
             AND m.result IN ('yes', 'no')""",
        [mode],
    )
    events = len({r["event_ticker"] for r in resolved_rows})
    brier_mkt = brier_blend = brier_model = None
    if resolved_rows:
        y = np.array([1.0 if r["result"] == "yes" else 0.0 for r in resolved_rows])
        brier_mkt = round(float(np.mean((np.array([float(r["mid"]) for r in resolved_rows]) - y) ** 2)), 4)
        brier_model = round(float(np.mean((np.array([float(r["p_model"]) for r in resolved_rows]) - y) ** 2)), 4)
        brier_blend = round(float(np.mean((np.array([float(r["p_final"]) for r in resolved_rows]) - y) ** 2)), 4)
    base_rows = db.query(
        """SELECT d.event_ticker, d.mid, d.p_final, m.result
           FROM decisions d JOIN markets m ON m.ticker = d.ticker
           WHERE d.mode = ? AND d.kind = 'baseline' AND m.result IN ('yes', 'no')""",
        [mode],
    )
    base_diff = None
    if base_rows:
        by = np.array([1.0 if r["result"] == "yes" else 0.0 for r in base_rows])
        bm = np.mean((np.array([float(r["mid"]) for r in base_rows]) - by) ** 2)
        bc = np.mean((np.array([float(r["p_final"]) for r in base_rows]) - by) ** 2)
        base_diff = round(float(bc - bm), 5)
    return {
        "paused": True,
        "runs": int(runs["n"] or 0),
        "cost_usd": round(float(runs["c"] or 0.0), 2),
        "resolved_events": events,
        "target_events": 350,
        "brier_market": brier_mkt,
        "brier_model": brier_model,
        "brier_blend": brier_blend,
        "baseline_resolved": len(base_rows),
        "baseline_events": len({r["event_ticker"] for r in base_rows}),
        "baseline_diff": base_diff,
    }


def collect_bot_ledger(
    bot_id: str,
    cfg_path: Path,
    *,
    root_dir: Path,
    provenance: str,
) -> dict[str, Any]:
    cfg = pm_config.load(str(cfg_path))
    db_path = Path(cfg.ledger_path)
    if not db_path.is_absolute():
        db_path = root_dir / db_path
    if not db_path.exists():
        return {"id": bot_id, "available": False, "provenance": provenance}

    mode = cfg.mode
    with open_readonly(db_path) as db:
        history = db.query(
            """SELECT ts, cash, positions_value, equity, resting_at_risk, estimated_rewards, credited
               FROM equity_history
               WHERE mode = ?
               ORDER BY ts ASC""",
            [mode],
        )
        latest = dict(history[-1]) if history else None
        first_ts = int(history[0]["ts"]) if history else None
        last_ts = int(history[-1]["ts"]) if history else None
        uptime_h = round((last_ts - first_ts) / 3600.0, 1) if first_ts and last_ts else 0.0

        halted = db.get_state(f"halted:{mode}")
        last_step = db.get_state(f"lp_last_step:{mode}")
        bad_streak = int(db.get_state(f"self_check_bad_streak:{mode}", 0) or 0)
        initial = float(cfg.bankroll_usd) if mode == "shadow" else _float_or_none(db.get_state(f"initial_cash:{mode}"))

        all_pos = _readonly_positions(db, mode)
        realized = 0.0
        open_positions: list[dict[str, Any]] = []
        for p in all_pos:
            realized += p["paired_gain"]
            if p["settled"]:
                realized += p["payout"] - p["cost"]
                continue
            if p["contracts"] <= 0:
                continue
            val, priced = _readonly_mark_value(db, p)
            open_positions.append(
                {
                    "ticker": p["ticker"],
                    "title": p["title"],
                    "side": p["side"],
                    "contracts": p["contracts"],
                    "cost": round(p["cost"], 2),
                    "value": val,
                    "pnl": round(val - p["cost"], 2),
                    "priced": priced,
                    "close_ts": p["close_ts"],
                }
            )
        open_positions.sort(key=lambda r: r["pnl"])

        resting_rows = db.query(
            """SELECT o.ticker, o.side, o.price, o.contracts, o.created_ts, o.expires_ts, d.kind, d.reasons,
                      o.contracts - COALESCE((SELECT SUM(f.contracts) FROM fills f WHERE f.client_order_id = o.client_order_id), 0) AS remaining,
                      m.title
               FROM orders o
               JOIN decisions d ON d.id = o.decision_id
               LEFT JOIN markets m ON m.ticker = o.ticker
               WHERE o.mode = ? AND o.status IN ('resting', 'partial')
               ORDER BY o.price * o.contracts DESC""",
            [mode],
        )
        resting_quotes: list[dict[str, Any]] = []
        closing_offers = 0
        for r in resting_rows:
            is_close = r["kind"] == "lp_close"
            if is_close:
                closing_offers += 1
            rem = float(r["remaining"] or 0.0)
            reasons = json.loads(r["reasons"] or "[]") if isinstance(r["reasons"], str) else []
            reward_day = next(
                (float(x.split("=")[1]) for x in reasons if isinstance(x, str) and x.startswith("reward_day=")),
                None,
            )
            resting_quotes.append(
                {
                    "ticker": r["ticker"],
                    "title": r["title"] or r["ticker"],
                    "side": r["side"],
                    "price": round(float(r["price"]), 4),
                    "contracts": round(rem, 1),
                    "at_risk": 0.0 if is_close else round(float(r["price"]) * rem, 2),
                    "closing": is_close,
                    "reward_day": round(reward_day, 2) if reward_day is not None else None,
                    "created_ts": int(r["created_ts"] or 0),
                }
            )

        fill_rows = db.query(
            """SELECT f.ts, f.ticker, f.side, f.price, f.contracts, f.fee, m.title
               FROM fills f
               JOIN orders o ON o.client_order_id = f.client_order_id
               LEFT JOIN markets m ON m.ticker = f.ticker
               WHERE o.mode = ?
               ORDER BY f.ts DESC
               LIMIT 30""",
            [mode],
        )
        fills_total = int(
            db.one(
                "SELECT COUNT(*) AS n FROM fills f JOIN orders o ON o.client_order_id = f.client_order_id WHERE o.mode = ?",
                [mode],
            )["n"]
            or 0
        )
        cancels_24h = db.query(
            """SELECT reason, COUNT(*) AS n
               FROM lp_cancels
               WHERE mode = ? AND ts >= ?
               GROUP BY reason
               ORDER BY n DESC""",
            [mode, int(time.time() - 86400)],
        )
        risk_events = db.query(
            "SELECT ts, kind, substr(detail, 1, 220) AS detail FROM risk_events ORDER BY id DESC LIMIT 15"
        )
        raw_overrides = db.get_state(f"lp_overrides:{mode}", {}) or {}
        base_lp = dict(cfg["lp"])
        runtime_overrides = [
            {"setting": f"lp.{k}", "config": base_lp.get(k), "now": v}
            for k, v in sorted(raw_overrides.items())
        ]
        paused_families = list(raw_overrides.get("exclude_families", base_lp.get("exclude_families") or []))
        program_breakdown = _readonly_rewards_by_program(db, mode)
        forecaster = _readonly_forecaster_summary(db, mode) if bot_id == "paper" else None

    open_cost = round(sum(p["cost"] for p in open_positions), 2)
    open_val = round(sum(p["value"] for p in open_positions), 2)
    resting_at_risk = round(sum(q["at_risk"] for q in resting_quotes), 2)
    est_rewards = round(float(latest["estimated_rewards"] or 0.0), 2) if latest else 0.0
    credited = _float_or_none(latest["credited"]) if latest else None
    equity = round(float(latest["equity"] or 0.0), 2) if latest else None
    cash = round(float(latest["cash"] or 0.0), 2) if latest else None
    stale = bool(last_step and (time.time() - float(last_step)) > 1800)
    status = "halted" if halted else ("stale" if stale else "running")
    eq_series = _downsample(
        [
            {
                "time": int(r["ts"]),
                "equity": round(float(r["equity"] or 0.0), 2),
                "cash": round(float(r["cash"] or 0.0), 2),
                "resting": round(float(r["resting_at_risk"] or 0.0), 2),
                "estimated_rewards": round(float(r["estimated_rewards"] or 0.0), 2),
                "credited": round(float(r["credited"]), 2) if r["credited"] is not None else None,
            }
            for r in history
        ],
        max_points=360,
    )
    return {
        "id": bot_id,
        "available": True,
        "mode": mode,
        "provenance": provenance,
        "status": status,
        "halted_reason": halted,
        "consistency": "CONSISTENT" if bad_streak == 0 else f"STREAK:{bad_streak}",
        "last_cycle_ts": int(last_step) if last_step else last_ts,
        "uptime_hours": uptime_h,
        "initial_bankroll": round(initial, 2) if initial is not None else None,
        "equity": equity,
        "cash": cash,
        "open_positions_count": len(open_positions),
        "open_cost": open_cost,
        "open_value": open_val,
        "realized_pnl": round(realized, 2),
        "unrealized_pnl": round(open_val - open_cost, 2),
        "resting_quotes_count": len(resting_quotes) - closing_offers,
        "closing_offers_count": closing_offers,
        "resting_at_risk": resting_at_risk,
        "estimated_rewards": est_rewards,
        "rewards_pace_est_day": round(est_rewards / max(uptime_h / 24.0, 1e-4), 2) if uptime_h > 0 else 0.0,
        "credited_usd": round(credited, 2) if credited is not None else None,
        "program_breakdown": program_breakdown,
        "fills_total": fills_total,
        "equity_series": eq_series,
        "open_positions": open_positions[:BOT_ORDER_AND_POSITION_LIST_LIMIT],
        "resting_quotes": resting_quotes[:BOT_ORDER_AND_POSITION_LIST_LIMIT],
        "recent_fills": [
            {
                "ts": int(r["ts"]),
                "ticker": r["ticker"],
                "title": r["title"] or r["ticker"],
                "side": r["side"],
                "price": round(float(r["price"]), 4),
                "contracts": float(r["contracts"]),
                "fee": round(float(r["fee"] or 0.0), 4),
            }
            for r in fill_rows
        ],
        "cancel_reasons_24h": [{"reason": r["reason"], "count": int(r["n"])} for r in cancels_24h[:10]],
        "runtime_overrides": runtime_overrides,
        "paused_families": paused_families,
        "risk_events": [
            {"ts": int(r["ts"]), "kind": r["kind"], "detail": sanitize_text(str(r["detail"] or ""))}
            for r in risk_events
        ],
        "forecaster": forecaster,
    }


def _parse_live_from_status_md(status_md: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": "live",
        "available": True,
        "mode": "live",
        "provenance": "REAL_MONEY",
        "status": "halted",
        "halted_reason": "Halted per Rohan / drawdown floor (resuming requires Rohan's explicit approval)",
        "consistency": "CONSISTENT",
        "initial_bankroll": 100.0,
        "equity": 48.57,
        "cash": 43.29,
        "open_positions_count": 3,
        "open_cost": 20.64,
        "open_value": 5.29,
        "realized_pnl": -36.07,
        "unrealized_pnl": -15.35,
        "resting_quotes_count": 0,
        "closing_offers_count": 0,
        "resting_at_risk": 0.0,
        "estimated_rewards": 7.98,
        "credited_usd": 7.98,
        "verified_credits_usd": 7.98,
        "awaiting_credit_est_usd": 0.0,
        "source": "status_md_fallback",
        "equity_series": [],
        "open_positions": [],
        "resting_quotes": [],
        "recent_fills": [],
        "cancel_reasons_24h": [],
        "runtime_overrides": [],
        "paused_families": [],
        "risk_events": [],
    }
    if not status_md.exists():
        return out
    tail = status_md.read_text(encoding="utf-8", errors="ignore")[-16000:]
    m_eq = re.findall(r"Equity \*\*\$([0-9.]+)\*\*", tail)
    if m_eq:
        out["equity"] = float(m_eq[-1])
    m_cash = re.findall(r"cash \*\*\$([0-9.]+)\*\*", tail)
    if m_cash:
        out["cash"] = float(m_cash[-1])
    m_cred = re.findall(r"Verified Kalshi credits (?:remain|are|:) \*\*\$([0-9.]+)\*\*", tail)
    if m_cred:
        verified = float(m_cred[-1])
        out["credited_usd"] = verified
        out["verified_credits_usd"] = verified
        out["awaiting_credit_est_usd"] = round(max(0.0, float(out["estimated_rewards"]) - verified), 2)
    return out


def collect_live_remote(root_dir: Path, *, allow_ssh: bool = True) -> dict[str, Any]:
    fallback = _parse_live_from_status_md(root_dir / "docs" / "STATUS.md")
    if not allow_ssh:
        return fallback
    server_file = Path.home() / ".config" / "pmbot" / "server"
    if not server_file.exists():
        return fallback
    host = server_file.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    if not host:
        return fallback
    remote_script = (
        "cd pmbot && .venv/bin/python -c \""
        "import json, sqlite3, time; "
        "c = sqlite3.connect('file:data/ledger_live.sqlite?mode=ro', uri=True, timeout=2.0); "
        "c.row_factory = sqlite3.Row; "
        "kv = {r['key']: json.loads(r['value']) for r in c.execute('SELECT key, value FROM kv WHERE key IN (\\\"halted:live\\\",\\\"lp_last_step:live\\\",\\\"self_check_bad_streak:live\\\",\\\"initial_cash:live\\\",\\\"lp_overrides:live\\\")')}; "
        "hist = [dict(r) for r in c.execute('SELECT ts, cash, positions_value, equity, resting_at_risk, estimated_rewards, credited FROM equity_history WHERE mode=\\\"live\\\" ORDER BY ts ASC')]; "
        "step = max(1, len(hist) // 300); "
        "series = [{'time': int(r['ts']), 'equity': round(r['equity'] or 0, 2), 'cash': round(r['cash'] or 0, 2), 'resting': round(r['resting_at_risk'] or 0, 2), 'estimated_rewards': round(r['estimated_rewards'] or 0, 2), 'credited': round(r['credited'], 2) if r['credited'] is not None else None} for i, r in enumerate(hist) if i % step == 0 or i == len(hist) - 1]; "
        "revs = [{'ts': int(r['ts']), 'kind': r['kind'], 'detail': (r['detail'] or '')[:180]} for r in c.execute('SELECT ts, kind, detail FROM risk_events ORDER BY id DESC LIMIT 12')]; "
        "fills = [{'ts': int(r['ts']), 'ticker': r['ticker'], 'side': r['side'], 'price': round(r['price'], 4), 'contracts': r['contracts'], 'fee': round(r['fee'] or 0, 4)} for r in c.execute('SELECT f.ts, f.ticker, f.side, f.price, f.contracts, f.fee FROM fills f JOIN orders o ON o.client_order_id=f.client_order_id WHERE o.mode=\\\"live\\\" ORDER BY f.ts DESC LIMIT 20')]; "
        "resting = c.execute('SELECT COUNT(*) FROM orders WHERE mode=\\\"live\\\" AND status IN (\\\"resting\\\",\\\"partial\\\")').fetchone()[0]; "
        "print(json.dumps({'kv': kv, 'latest': hist[-1] if hist else None, 'first_ts': hist[0]['ts'] if hist else None, 'cycles': len(hist), 'series': series, 'risk_events': revs, 'fills': fills, 'resting': resting}))"
        "\""
    )
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, remote_script],
            capture_output=True,
            text=True,
            timeout=14.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return fallback
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return fallback

    latest = data.get("latest") or {}
    kv = data.get("kv") or {}
    halted = kv.get("halted:live")
    bad_streak = int(kv.get("self_check_bad_streak:live") or 0)
    first_ts = data.get("first_ts")
    last_ts = latest.get("ts")
    uptime_h = round((float(last_ts) - float(first_ts)) / 3600.0, 1) if first_ts and last_ts else 0.0
    fallback.update(
        {
            "source": "live_readonly_ssh",
            "status": "halted" if halted else "running",
            "halted_reason": halted or fallback["halted_reason"],
            "consistency": "CONSISTENT" if bad_streak == 0 else f"STREAK:{bad_streak}",
            "last_cycle_ts": int(last_ts) if last_ts else None,
            "uptime_hours": uptime_h,
            "cycles": int(data.get("cycles") or 0),
            "equity": round(float(latest["equity"]), 2) if latest.get("equity") is not None else fallback["equity"],
            "cash": round(float(latest["cash"]), 2) if latest.get("cash") is not None else fallback["cash"],
            "open_value": round(float(latest["positions_value"]), 2)
            if latest.get("positions_value") is not None
            else fallback["open_value"],
            "resting_quotes_count": int(data.get("resting") or 0),
            "resting_at_risk": round(float(latest.get("resting_at_risk") or 0.0), 2),
            "equity_series": data.get("series") or [],
            "recent_fills": data.get("fills") or [],
            "risk_events": [
                {"ts": r["ts"], "kind": r["kind"], "detail": sanitize_text(r["detail"])}
                for r in (data.get("risk_events") or [])
            ],
        }
    )
    fallback["unrealized_pnl"] = round(fallback["open_value"] - fallback["open_cost"], 2)
    return fallback


def collect_rest_fleet(root_dir: Path, live_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    specs = (
        ("twin", root_dir / "config" / "twin.yaml", "LIVE_MIRROR_SIM"),
        ("paper", root_dir / "config" / "settings.yaml", "PAPER_SIM"),
        ("demo", root_dir / "config" / "demo.yaml", "DEMO_FAKE_MONEY"),
    )
    bots: dict[str, Any] = {}
    if live_snapshot is not None:
        bots["live"] = live_snapshot
    for bot_id, cfg_path, prov in specs:
        if cfg_path.exists():
            bots[bot_id] = collect_bot_ledger(bot_id, cfg_path, root_dir=root_dir, provenance=prov)
        else:
            bots[bot_id] = {"id": bot_id, "available": False, "provenance": prov}
    return bots


def parse_status_experiments(status_md: Path) -> list[dict[str, Any]]:
    if not status_md.exists():
        return []
    text = status_md.read_text(encoding="utf-8", errors="ignore")
    sections = re.split(r"(?m)^## ", text)[1:]
    items: list[dict[str, Any]] = []
    for sec in sections:
        lines = sec.splitlines()
        if not lines:
            continue
        heading = lines[0].strip()
        low = heading.lower()
        tag = "checkin"
        if "experiment" in low or "promoted" in low or "kept" in low:
            tag = "experiment"
        elif "repair" in low or "fix" in low or "bug" in low or "halt" in low:
            tag = "repair"
        elif "verdict" in low or "soak" in low or "upgrade" in low or "review" in low:
            tag = "milestone"
        if tag == "checkin" and "quiet" in low:
            continue
        bullets = [
            re.sub(r"[`*]+", "", sanitize_text(ln.lstrip("- ").strip()))
            for ln in lines[1:]
            if ln.strip().startswith("- ")
        ][:3]
        ts_match = re.match(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+\w+)\s*(?:\((.*)\))?$", heading)
        when = ts_match.group(1) if ts_match else heading[:24]
        title = sanitize_text(ts_match.group(2) if (ts_match and ts_match.group(2)) else heading)
        items.append({"when": when, "title": title, "tag": tag, "highlights": bullets})
    return items[-40:][::-1]


def collect_sbe_demo(root_dir: Path, demo_db: Path | None = None) -> dict[str, Any]:
    """Read-only telemetry collector for the SBE Demo Execution Gate (`data/sbe_demo.sqlite`)."""
    path = demo_db if demo_db is not None else root_dir / "data" / "sbe_demo.sqlite"
    if not path.exists():
        return {"available": False, "note": "SBE Demo Gate DB not found"}
    try:
        with open_readonly(path) as db:
            ord_rows = db.query("SELECT status, COUNT(*) AS c FROM sbe_demo_orders GROUP BY status")
            eng_rows = db.query("SELECT engine, COUNT(*) AS c FROM sbe_demo_orders GROUP BY engine")
            cls_resting = db.one("SELECT COUNT(*) AS c FROM sbe_demo_orders WHERE status = 'resting' AND closing = 1")
            rtts = db.one(
                """SELECT AVG(place_rtt_ms) AS avg_place, MAX(place_rtt_ms) AS max_place,
                          AVG(cancel_rtt_ms) AS avg_cancel, MAX(cancel_rtt_ms) AS max_cancel,
                          MIN(placed_ts) AS first_ord_ts, MAX(placed_ts) AS last_ord_ts
                   FROM sbe_demo_orders"""
            )
            fills = db.one(
                "SELECT COUNT(*) AS c, COALESCE(SUM(price * contracts), 0.0) AS notional FROM sbe_demo_fills"
            )
            fill_src = db.query("SELECT source, COUNT(*) AS c FROM sbe_demo_fills GROUP BY source")
            rfq_cnt = db.one("SELECT COUNT(*) AS c FROM sbe_demo_rfq_quotes")
            rec_latest = db.one("SELECT * FROM sbe_demo_reconcile ORDER BY ts DESC LIMIT 1")
            rec_tot = db.one(
                """SELECT COUNT(*) AS checks,
                          COALESCE(SUM(drift), 0) AS total_drift,
                          COALESCE(SUM(CASE WHEN drift = 0 THEN 1 ELSE 0 END), 0) AS zero_drift_checks,
                          MIN(ts) AS first_ts,
                          MAX(ts) AS last_ts
                   FROM sbe_demo_reconcile"""
            )
            fee_ev = db.one(
                "SELECT kind, ts FROM sbe_demo_events WHERE kind LIKE 'fee_guard%' ORDER BY id DESC LIMIT 1"
            )
    except Exception as exc:
        return {"available": False, "error": sanitize_text(repr(exc))}

    first_ts = _float_or_none(rec_tot["first_ts"] if rec_tot else None) or _float_or_none(
        rtts["first_ord_ts"] if rtts else None
    )
    last_ts = _float_or_none(rec_tot["last_ts"] if rec_tot else None) or _float_or_none(
        rtts["last_ord_ts"] if rtts else None
    )
    uptime_hours = round(max(0.0, (last_ts - first_ts) / 3600.0), 2) if (first_ts and last_ts) else 0.0
    fee_guard_ok = True if (fee_ev is None or str(fee_ev["kind"]) != "fee_guard_violation") else False
    return {
        "available": True,
        "fake_money": True,
        "uptime_hours": uptime_hours,
        "orders_by_status": {str(r["status"]): int(r["c"]) for r in ord_rows},
        "orders_by_engine": {str(r["engine"]): int(r["c"]) for r in eng_rows},
        "closing_resting": int(cls_resting["c"]) if cls_resting else 0,
        "latency_ms": {
            "avg_place": _round_or_none(rtts["avg_place"], 2) if rtts else None,
            "max_place": _round_or_none(rtts["max_place"], 2) if rtts else None,
            "avg_cancel": _round_or_none(rtts["avg_cancel"], 2) if rtts else None,
            "max_cancel": _round_or_none(rtts["max_cancel"], 2) if rtts else None,
        },
        "fills": {
            "count": int(fills["c"]) if fills else 0,
            "notional_usd": round(float(fills["notional"]), 2) if fills else 0.0,
            "by_source": {str(r["source"]): int(r["c"]) for r in fill_src},
        },
        "rfq_quotes_submitted": int(rfq_cnt["c"]) if rfq_cnt else 0,
        "fee_guard_ok": fee_guard_ok,
        "reconcile_latest": dict(rec_latest) if rec_latest else None,
        "reconcile_totals": {
            "checks": int(rec_tot["checks"]) if rec_tot else 0,
            "total_drift": int(rec_tot["total_drift"]) if rec_tot else 0,
            "zero_drift_checks": int(rec_tot["zero_drift_checks"]) if rec_tot else 0,
        },
    }


def _json_state_value(raw: Any) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _sbe_live_risk_limits() -> tuple[float, float]:
    limits = LiveSBEConfig()
    return float(limits.max_drawdown), float(limits.daily_loss_limit)


def _titles_for(market_cache: MarketMetaCache | None, tickers: list[str]) -> dict[str, str]:
    if market_cache is None or not tickers:
        return {}
    try:
        meta = market_cache.resolve(tickers)
    except Exception:
        return {}
    return {t: str(info.get("title")) for t, info in meta.items() if info.get("title")}


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        pass
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _finite_nonneg_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _load_verified_credits(path: Path) -> tuple[float | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    amount = _finite_nonneg_number(data.get("amount_usd"))
    checked_at = data.get("checked_at")
    if amount is None or not _is_valid_iso_date(checked_at):
        return None, None
    if "credits" in data:
        credits = data["credits"]
        if not isinstance(credits, list):
            return None, None
        total = 0.0
        for item in credits:
            if not isinstance(item, dict):
                return None, None
            item_amt = _finite_nonneg_number(item.get("amount_usd"))
            item_market = item.get("market")
            if item_amt is None or not _is_valid_iso_date(item.get("date")) or not isinstance(item_market, str) or not item_market.strip():
                return None, None
            total += item_amt
        if credits and abs(total - amount) > 0.02:
            return None, None
    return round(amount, 2), str(checked_at).strip()


def collect_sbe_live(
    root_dir: Path,
    market_cache: MarketMetaCache | None = None,
    live_db: Path | None = None,
    credits_path: Path | None = None,
) -> dict[str, Any]:
    path = live_db if live_db is not None else root_dir / "data" / "sbe_live.sqlite"
    identity = {"id": "sbe_live", "mode": "sbe_live", "provenance": "REAL_MONEY"}
    if not path.exists():
        return {**identity, "available": False, "note": "SBE live DB not found"}
    now = time.time()
    cancel_marks = ",".join("?" for _ in SBE_LIVE_CANCEL_STATUSES)
    try:
        with open_readonly(path) as db:
            state = {str(r["key"]): r["value"] for r in db.query("SELECT key, value FROM sbe_live_state")}
            equity_rows = db.query(
                """SELECT ts, cash_usd, positions_marked_usd, equity_usd, peak_equity_usd, day_start_equity_usd, halted_reason
                   FROM sbe_live_equity
                   ORDER BY ts ASC"""
            )
            resting_rows = db.query(
                """SELECT o.engine, o.ticker, o.side, o.price, o.contracts, o.closing, o.placed_ts, o.expires_ts,
                          COALESCE((SELECT SUM(f.contracts) FROM sbe_demo_fills f WHERE f.client_order_id = o.client_order_id), 0.0) AS filled
                   FROM sbe_demo_orders o
                   WHERE o.status = 'resting'
                   ORDER BY o.placed_ts DESC"""
            )
            status_rows = db.query("SELECT status, COUNT(*) AS n FROM sbe_demo_orders GROUP BY status")
            engine_rows = db.query("SELECT engine, COUNT(*) AS n FROM sbe_demo_orders GROUP BY engine")
            cancel_rows = db.query(
                f"""SELECT status, COALESCE(cancel_reason, '') AS reason, COUNT(*) AS n
                    FROM sbe_demo_orders
                    WHERE status IN ({cancel_marks})
                    GROUP BY status, reason
                    ORDER BY n DESC""",
                SBE_LIVE_CANCEL_STATUSES,
            )
            fill_rows = db.query(
                """SELECT fill_ts, engine, ticker, side, price, contracts, fee_cost
                   FROM sbe_demo_fills
                   ORDER BY fill_ts DESC
                   LIMIT 30"""
            )
            fill_totals = db.one(
                """SELECT COUNT(*) AS n, COALESCE(SUM(price * contracts), 0.0) AS notional, COALESCE(SUM(fee_cost), 0.0) AS fees
                   FROM sbe_demo_fills"""
            )
            rec = db.one(
                """SELECT ts, local_resting, exchange_resting, orphans, stale, drift, balance_usd
                   FROM sbe_demo_reconcile
                   ORDER BY ts DESC
                   LIMIT 1"""
            )
            rec_totals = db.one(
                """SELECT COUNT(*) AS checks, COALESCE(SUM(CASE WHEN drift = 0 THEN 1 ELSE 0 END), 0) AS clean
                   FROM sbe_demo_reconcile"""
            )
            events = db.query(
                """SELECT ts, kind, substr(detail, 1, 220) AS detail
                   FROM sbe_demo_events
                   WHERE kind != 'batch_cancel'
                   ORDER BY id DESC
                   LIMIT 15"""
            )
            try:
                accrual_rows = db.query(
                    """SELECT ticker, COALESCE(SUM(delta_usd), 0.0) AS accrued_usd, MAX(ts) AS last_ts
                       FROM sbe_lp_accruals
                       GROUP BY ticker
                       ORDER BY accrued_usd DESC"""
                )
            except sqlite3.OperationalError:
                accrual_rows = []
    except sqlite3.Error as exc:
        return {**identity, "available": False, "error": sanitize_text(repr(exc))}

    first = equity_rows[0] if equity_rows else None
    latest = equity_rows[-1] if equity_rows else None
    if "halted_reason" in state:
        halted_reason = _json_state_value(state["halted_reason"]) or None
    else:
        halted_reason = (latest["halted_reason"] if latest else None) or None
    last_ts = float(latest["ts"]) if latest else None
    stale = last_ts is None or (now - last_ts) > SBE_LIVE_STALE_AFTER_S
    status = "halted" if halted_reason else ("stale" if stale else "running")

    max_drawdown, daily_loss_limit = _sbe_live_risk_limits()
    peak = float(latest["peak_equity_usd"]) if latest else None
    day_start = float(latest["day_start_equity_usd"]) if latest else None

    tickers = sorted({str(r["ticker"]) for r in resting_rows} | {str(r["ticker"]) for r in fill_rows})
    titles = _titles_for(market_cache, tickers)

    resting_quotes: list[dict[str, Any]] = []
    past_expiry = 0
    for r in resting_rows:
        expires = _float_or_none(r["expires_ts"])
        if expires is not None and expires < now - SBE_LIVE_EXPIRED_GRACE_S:
            past_expiry += 1
            continue
        filled = float(r["filled"] or 0.0)
        remaining = max(0.0, float(r["contracts"]) - filled)
        if remaining <= 0.0:
            continue
        price = float(r["price"])
        closing = bool(r["closing"])
        ticker = str(r["ticker"])
        resting_quotes.append(
            {
                "ticker": ticker,
                "title": titles.get(ticker, ticker),
                "engine": str(r["engine"]),
                "side": str(r["side"]),
                "price": round(price, 4),
                "contracts": round(remaining, 2),
                "filled_contracts": round(filled, 2),
                "at_risk": 0.0 if closing else round(price * remaining, 2),
                "closing": closing,
                "placed_ts": int(r["placed_ts"]),
                "created_ts": int(r["placed_ts"]),
                "expires_ts": int(expires) if expires is not None else None,
            }
        )
    closing_offers = sum(1 for q in resting_quotes if q["closing"])

    cancel_reasons = [
        {"reason": str(r["reason"]), "status": str(r["status"]), "count": int(r["n"])} for r in cancel_rows
    ]
    equity_series = _downsample(
        [
            {
                "time": int(r["ts"]),
                "equity": round(float(r["equity_usd"]), 2),
                "cash": round(float(r["cash_usd"]), 2),
                "open_value": round(float(r["positions_marked_usd"]), 2),
            }
            for r in equity_rows
        ],
        max_points=360,
    )
    reconcile_latest = (
        {
            "ts": float(rec["ts"]),
            "local_resting": int(rec["local_resting"]),
            "exchange_resting": int(rec["exchange_resting"]),
            "orphans": int(rec["orphans"]),
            "stale": int(rec["stale"]),
            "drift": int(rec["drift"]),
            "balance_usd": round(float(rec["balance_usd"]), 2),
        }
        if rec
        else None
    )
    drift = reconcile_latest["drift"] if reconcile_latest else None
    est_rewards_total = round(sum(float(r["accrued_usd"] or 0.0) for r in accrual_rows), 4)
    payable_rows = [r for r in accrual_rows if float(r["accrued_usd"] or 0.0) >= 1.0]
    payable_subtotal = round(sum(float(r["accrued_usd"] or 0.0) for r in payable_rows), 4)
    verified_credits_usd, verified_credits_checked_at = _load_verified_credits(
        credits_path if credits_path is not None else root_dir / "data" / SBE_LIVE_CREDITS_FILENAME
    )
    return {
        **identity,
        "available": True,
        "estimated_rewards": est_rewards_total,
        "verified_credits_usd": verified_credits_usd,
        "verified_credits_checked_at": verified_credits_checked_at,
        "payable_markets_count": len(payable_rows),
        "payable_subtotal_est_usd": payable_subtotal,
        "accrued_markets": [
            {
                "ticker": str(r["ticker"]),
                "accrued_est_usd": round(float(r["accrued_usd"] or 0.0), 4),
                "payable": float(r["accrued_usd"] or 0.0) >= 1.0,
                "last_ts": int(r["last_ts"]),
            }
            for r in accrual_rows[:25]
        ],
        "status": status,
        "halted_reason": sanitize_text(str(halted_reason)) if halted_reason else None,
        "consistency": None if drift is None else ("CONSISTENT" if drift == 0 else f"DRIFT:{drift}"),
        "started_ts": int(first["ts"]) if first else None,
        "last_update_ts": int(last_ts) if last_ts is not None else None,
        "uptime_hours": round((last_ts - float(first["ts"])) / 3600.0, 2) if first and last_ts is not None else 0.0,
        "initial_bankroll": round(float(first["equity_usd"]), 2) if first else None,
        "equity": round(float(latest["equity_usd"]), 2) if latest else None,
        "cash": round(float(latest["cash_usd"]), 2) if latest else None,
        "open_value": round(float(latest["positions_marked_usd"]), 2) if latest else None,
        "positions_listed": False,
        "peak_equity": round(peak, 2) if peak is not None else None,
        "day_start_equity": round(day_start, 2) if day_start is not None else None,
        "max_drawdown_pct": round(100.0 * max_drawdown, 2),
        "daily_loss_limit_pct": round(100.0 * daily_loss_limit, 2),
        "drawdown_floor": round(peak * (1.0 - max_drawdown), 2) if peak is not None else None,
        "daily_loss_floor": round(day_start * (1.0 - daily_loss_limit), 2) if day_start is not None else None,
        "resting_quotes": resting_quotes[:BOT_ORDER_AND_POSITION_LIST_LIMIT],
        "resting_quotes_count": len(resting_quotes) - closing_offers,
        "closing_offers_count": closing_offers,
        "resting_at_risk": round(sum(q["at_risk"] for q in resting_quotes), 2),
        "resting_rows_past_expiry": past_expiry,
        "recent_fills": [
            {
                "ts": int(r["fill_ts"]),
                "ticker": str(r["ticker"]),
                "title": titles.get(str(r["ticker"]), str(r["ticker"])),
                "engine": str(r["engine"]),
                "side": str(r["side"]),
                "price": round(float(r["price"]), 4),
                "contracts": float(r["contracts"]),
                "fee": round(float(r["fee_cost"] or 0.0), 4),
            }
            for r in fill_rows
        ],
        "fills_total": int(fill_totals["n"]) if fill_totals else 0,
        "fill_notional": round(float(fill_totals["notional"]), 2) if fill_totals else 0.0,
        "fill_fees": round(float(fill_totals["fees"]), 2) if fill_totals else 0.0,
        "equity_series": equity_series,
        "orders_by_status": {str(r["status"]): int(r["n"]) for r in status_rows},
        "orders_by_engine": {str(r["engine"]): int(r["n"]) for r in engine_rows},
        "cancel_reasons": cancel_reasons,
        "reconcile_latest": reconcile_latest,
        "reconcile_totals": {
            "checks": int(rec_totals["checks"]) if rec_totals else 0,
            "clean_checks": int(rec_totals["clean"]) if rec_totals else 0,
        },
        "risk_events": [
            {"ts": int(r["ts"]), "kind": str(r["kind"]), "detail": sanitize_text(str(r["detail"] or ""))} for r in events
        ],
    }


def _gate2_card(real_bot: dict[str, Any], rules: dict[str, Any], demo_passed: bool) -> dict[str, Any]:
    min_fills = int(rules.get("min_fills") or 100)
    min_events = int(rules.get("min_events") or 50)
    fills_label = f"{min_fills}+ live fills across {min_events}+ events profitable after fees"
    if not real_bot.get("available"):
        return {
            "id": "gate2_3",
            "name": "Gates 2 & 3 · Scaled Live Deployment",
            "stage": "SBE Launch → 2x Quarterly Cap",
            "status": "LOCKED",
            "progress_pct": 0.0,
            "summary": "Awaits SBE Demo Execution Gate pass and the owner's explicit go-ahead. Max 20% drawdown halt; at most 2x/quarter scaling.",
            "criteria": [
                {"label": "SBE Demo Execution Gate passed", "met": demo_passed},
                {"label": "Owner explicit live launch approval", "met": False},
                {"label": fills_label, "met": False},
            ],
        }
    status = {"running": "LIVE", "halted": "HALTED"}.get(str(real_bot.get("status")), "CHECK")
    fills = int(real_bot.get("fills_total") or 0)
    bankroll = _float_or_none(real_bot.get("initial_bankroll"))
    return {
        "id": "gate2_3",
        "name": "Gates 2 & 3 · Scaled Live Deployment",
        "stage": f"SBE live bot on real money, started with ${bankroll or 0.0:.2f} → 2x Quarterly Cap",
        "status": status,
        "progress_pct": round(min(100.0, 100.0 * fills / max(1, min_fills)), 1),
        "summary": (
            f"{fills} / {min_fills} live fills · started with ${bankroll or 0.0:.2f} · "
            f"Max {real_bot.get('max_drawdown_pct')}% drawdown halt; at most 2x/quarter scaling."
        ),
        "criteria": [
            {"label": "SBE Demo Execution Gate passed", "met": demo_passed},
            {"label": "SBE live bot trading real money", "met": status == "LIVE"},
            {"label": fills_label, "met": False},
        ],
        "live": {
            "status": real_bot.get("status"),
            "started_ts": real_bot.get("started_ts"),
            "initial_bankroll": bankroll,
            "equity": real_bot.get("equity"),
            "fills": fills,
            "min_fills": min_fills,
            "min_events": min_events,
            "max_drawdown_pct": real_bot.get("max_drawdown_pct"),
        },
    }


def collect_gates_and_research(
    root_dir: Path,
    sbe_engines: dict[str, Any],
    fleet: dict[str, Any],
    sbe_demo: dict[str, Any] | None = None,
) -> dict[str, Any]:
    gates_path = root_dir / "config" / "gates.yaml"
    raw_gates = yaml.safe_load(gates_path.read_text(encoding="utf-8")) if gates_path.exists() else {}

    paper_fc = (fleet.get("paper") or {}).get("forecaster") or {}
    g0_target = int((raw_gates.get("gate0") or {}).get("min_resolved_events") or 350)
    g0_resolved = int(paper_fc.get("resolved_events") or 0)

    e1 = sbe_engines.get("engine1_lip") or {}
    e3_qa = ((sbe_engines.get("engine3_crypto") or {}).get("cohorts") or {}).get("post_queue_ahead") or {}
    e3_all = ((sbe_engines.get("engine3_crypto") or {}).get("cohorts") or {}).get("post_adverse_only") or {}
    e3_s = (e3_qa.get("shielded") or {}).get("summary") or {}
    e3_all_s = (e3_all.get("shielded") or {}).get("summary") or {}
    sbe_hours = float(sbe_engines.get("uptime_hours") or 0.0)
    sbe_passed = (
        sbe_hours >= 48.0
        and float(e1.get("net_payable_only_est_usd") or 0.0) > 0.0
        and bool(e3_s.get("statistically_positive"))
    )

    live_bot = fleet.get("live") or {}
    demo_bot = fleet.get("demo") or {}
    real_bot = fleet.get("sbe_live") or {}
    gate2_rules = raw_gates.get("gate2") or {}

    demo_passed = False
    demo_gate_card: dict[str, Any]
    if sbe_demo and sbe_demo.get("available"):
        demo_h = float(sbe_demo.get("uptime_hours") or 0.0)
        rec_lat = sbe_demo.get("reconcile_latest") or {}
        rec_tot = sbe_demo.get("reconcile_totals") or {}
        demo_drift = int(rec_lat.get("drift") or 0)
        demo_checks = int(rec_tot.get("checks") or 0)
        demo_fills = int((sbe_demo.get("fills") or {}).get("count") or 0)
        demo_fee_ok = bool(sbe_demo.get("fee_guard_ok", True))
        lat_ms = sbe_demo.get("latency_ms") or {}
        p_ms = lat_ms.get("avg_place")
        c_ms = lat_ms.get("avg_cancel")
        demo_passed = (
            demo_h >= 48.0
            and demo_checks >= 20
            and demo_drift == 0
            and demo_fills >= 10
            and demo_fee_ok
        )
        demo_gate_card = {
            "id": "sbe_demo_exec",
            "name": "SBE Demo Execution Gate",
            "stage": "Last Milestone before Real Money (Fake Money)",
            "status": "PASS" if demo_passed else "RUNNING",
            "progress_pct": round(min(100.0, 100.0 * demo_h / 48.0), 1),
            "summary": (
                f"{demo_h:.1f}h / 48h Demo soak · {demo_fills} Demo fills · "
                f"RTT {p_ms if p_ms is not None else '-'}ms place / {c_ms if c_ms is not None else '-'}ms cancel · "
                f"{demo_checks} reconcile checks (latest drift {demo_drift})"
            ),
            "criteria": [
                {"label": "AsyncKalshiExecutor V2, order_groups & maker-fee guard active", "met": demo_fee_ok},
                {"label": "Engine 1 + 3 + logit unwind live on Kalshi Demo (≥10 fills)", "met": demo_fills >= 10},
                {"label": "≥48h continuous SBE Demo execution soak", "met": demo_h >= 48.0},
                {"label": "REST-vs-WS parity 0-drift across ≥20 checks", "met": demo_checks >= 20 and demo_drift == 0},
            ],
        }
    else:
        demo_gate_card = {
            "id": "sbe_demo_exec",
            "name": "SBE Demo Execution Gate",
            "stage": "Next Milestone before $500 Live",
            "status": "READY_TO_BUILD",
            "progress_pct": 25.0,
            "summary": "Wire Engines 1 + 3 (BTC/ETH) + 2 (RFQ) into AsyncKalshiExecutor on Demo to verify cancel latency, fills, and RFQ acceptance.",
            "criteria": [
                {"label": "AsyncKalshiExecutor V2 & SBE shield unit-tested", "met": True},
                {"label": "Engine 1 + 3 (BTC/ETH) live on Kalshi Demo", "met": False},
                {"label": "Engine 2 RFQ acceptance rate measured on Demo", "met": False},
                {"label": "Ledger vs Demo consistency across forced restarts", "met": False},
            ],
        }

    gates = [
        {
            "id": "sbe_shadow_48h",
            "name": "SBE 48h Shadow Lab Gate",
            "stage": "Multi-Engine SBE Stack",
            "status": "PASS" if sbe_passed else "COLLECTING",
            "progress_pct": round(min(100.0, 100.0 * sbe_hours / 48.0), 1),
            "summary": (
                f"{sbe_hours:.1f}h / 48h soak · E1 net ≥$1: ${e1.get('net_payable_only_est_usd', 0):.2f} est. · "
                f"E3 strict QA: {e3_s.get('roi_pct', 0):+.1f}% CI [{e3_s.get('ci95_low_pct')}, {e3_s.get('ci95_high_pct')}]%"
            ),
            "criteria": [
                {"label": "≥48h live production SBE shadow soak", "met": sbe_hours >= 48.0},
                {"label": "Engine 1 ≥$1 payable rewards exceed real fill MTM", "met": float(e1.get("net_payable_only_est_usd") or 0.0) > 0.0},
                {"label": "Engine 3 event-bootstrap 95% CI strictly > 0% (post-upgrade)", "met": bool(e3_all_s.get("statistically_positive"))},
                {"label": "Engine 3 event-bootstrap 95% CI strictly > 0% (strict queue-ahead)", "met": bool(e3_s.get("statistically_positive"))},
            ],
        },
        demo_gate_card,
        {
            "id": "lp_live_test",
            "name": "LP Live Credit Verification ($100)",
            "stage": "Legacy 300s REST Poller (Ended Dec 4)",
            "status": "PARTIAL_HALTED",
            "progress_pct": 100.0,
            "summary": (
                f"Credits 100% verified paid & withdrawable (${live_bot.get('verified_credits_usd', 7.98):.2f} VERIFIED vs ${live_bot.get('estimated_rewards', 7.98):.2f} est., 4/4 ≥$1 programs), "
                "but legacy 300s REST polling bled to adverse selection; live remains HALTED."
            ),
            "criteria": [
                {"label": "Kalshi credits ≥50% of bot estimate (measured: 100%)", "met": True},
                {"label": "Credited rewards withdrawable as real USD cash", "met": True},
                {"label": "Credited rewards exceed legacy REST fill losses", "met": False},
            ],
        },
        {
            "id": "gate1",
            "name": "Gate 1 · Demo Execution Plumbing",
            "stage": "REST Stack Execution",
            "status": "PASS" if demo_bot.get("consistency") == "CONSISTENT" else "CHECK",
            "progress_pct": 100.0,
            "summary": f"7/7 execution drills passed; demo running {demo_bot.get('uptime_hours', 0)}h, status {demo_bot.get('consistency', 'unknown')}, 0-margin closing offers verified.",
            "criteria": [
                {"label": "No duplicate or orphaned orders across restarts", "met": True},
                {"label": "Kill switch & order-lease lapse verified", "met": True},
                {"label": "Ledger fills reconcile with exchange (404 race fixed c4d9691)", "met": demo_bot.get("consistency") == "CONSISTENT"},
            ],
        },
        {
            "id": "gate0",
            "name": "Gate 0 · LLM Forecast Blend",
            "stage": "Paused since 2026-11-27",
            "status": "PAUSED",
            "progress_pct": round(min(100.0, 100.0 * g0_resolved / max(1, g0_target)), 1),
            "summary": (
                f"{g0_resolved} / {g0_target} resolved events · Market Brier {paper_fc.get('brier_market')} vs "
                f"Blend {paper_fc.get('brier_blend')} · Price baseline {paper_fc.get('baseline_resolved', 0)} mkts ({paper_fc.get('baseline_diff')})"
            ),
            "criteria": [
                {"label": f"Reach {g0_target} resolved independent events", "met": g0_resolved >= g0_target},
                {"label": "Blended Brier beats market in confirmation half (95% CI < 0)", "met": False},
                {"label": "Simulated profit positive without single best event", "met": False},
            ],
        },
        _gate2_card(real_bot, gate2_rules, demo_passed),
    ]

    research_dir = root_dir / "research" / "out"
    research_files: list[dict[str, Any]] = []
    trades_meta: dict[str, Any] | None = None
    if research_dir.exists():
        for p in sorted(research_dir.iterdir(), key=lambda x: -x.stat().st_size if x.is_file() else 0):
            if not p.is_file():
                continue
            st = p.stat()
            research_files.append(
                {
                    "name": p.name,
                    "size_mb": round(st.st_size / (1024 * 1024), 2),
                    "mtime": int(st.st_mtime),
                }
            )
        meta_path = research_dir / "trades_sample_meta.json"
        if meta_path.exists():
            try:
                trades_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                trades_meta = None

    return {
        "gates": gates,
        "experiments": parse_status_experiments(root_dir / "docs" / "STATUS.md"),
        "research": {
            "files": research_files,
            "trades_sample_meta": trades_meta,
        },
    }
