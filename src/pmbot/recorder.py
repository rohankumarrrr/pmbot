"""Rotating compressed JSONL tape recorder for decoded Kalshi SBE events."""

from __future__ import annotations

import datetime as dt
import gzip
import json
import math
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from typing import Any, TextIO

from .kalshi.ws import ControlMessage, StreamEvent


@dataclass(slots=True)
class RecorderStats:
    events_written: int
    bytes_written: int
    files_rotated: int
    events_by_type: dict[str, int]
    events_per_sec: float
    window_events_per_sec: float
    latency_samples: int
    latency_ms_p50: float | None
    latency_ms_p95: float | None
    latency_ms_p99: float | None
    latency_ms_max: float | None
    current_file: str | None


def _to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    return str(value)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    idx = min(len(sorted_vals) - 1, max(0, int(math.ceil(pct * len(sorted_vals))) - 1))
    return sorted_vals[idx]


def iter_tape(path: str | Path) -> Iterator[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


class SBERecorder:
    def __init__(
        self,
        output_dir: str | Path = "data/tape",
        *,
        prefix: str = "sbe",
        rotate_max_bytes: int = 32 * 1024 * 1024,
        rotate_interval_s: float = 3600.0,
        rotate_max_events: int | None = None,
        compresslevel: int = 1,
        record_control: bool = False,
        telemetry_interval_s: float = 30.0,
        latency_window: int = 4096,
        on_telemetry: Callable[[RecorderStats], None] | None = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.prefix = prefix
        self.rotate_max_bytes = rotate_max_bytes
        self.rotate_interval_s = rotate_interval_s
        self.rotate_max_events = rotate_max_events
        self.compresslevel = compresslevel
        self.record_control = record_control
        self.telemetry_interval_s = telemetry_interval_s
        self.on_telemetry = on_telemetry

        self._fh: TextIO | None = None
        self._current_path: Path | None = None
        self._file_seq = 0
        self._file_opened_mono = 0.0
        self._file_bytes = 0
        self._file_events = 0

        self._started_mono = time.monotonic()
        self._window_start_mono = self._started_mono
        self._window_events = 0
        self._total_events = 0
        self._total_bytes = 0
        self._files_rotated = 0
        self._counts: Counter[str] = Counter()
        self._latencies: deque[float] = deque(maxlen=latency_window)

    @property
    def current_path(self) -> Path | None:
        return self._current_path

    def _open_chunk(self, now_mono: float) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = self.output_dir / f"{self.prefix}_{stamp}_{self._file_seq:04d}.jsonl.gz"
        self._file_seq += 1
        self._fh = gzip.open(path, "wt", encoding="utf-8", compresslevel=self.compresslevel)
        self._current_path = path
        self._file_opened_mono = now_mono
        self._file_bytes = 0
        self._file_events = 0

    def _needs_rotation(self, now_mono: float) -> bool:
        if self._fh is None:
            return True
        if self.rotate_max_bytes > 0 and self._file_bytes >= self.rotate_max_bytes:
            return True
        if self.rotate_interval_s > 0 and (now_mono - self._file_opened_mono) >= self.rotate_interval_s:
            return True
        if self.rotate_max_events is not None and self._file_events >= self.rotate_max_events:
            return True
        return False

    def rotate(self) -> Path | None:
        prev = self._current_path
        if self._fh is not None:
            self._fh.flush()
            self._fh.close()
            self._fh = None
            self._files_rotated += 1
        return prev

    def flush(self) -> None:
        if self._fh is not None:
            self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            self._fh.close()
            self._fh = None

    def __enter__(self) -> SBERecorder:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def record(self, event: StreamEvent, *, recv_ts_ms: int | None = None) -> bool:
        if isinstance(event, ControlMessage) and not self.record_control:
            return False
        now_mono = time.monotonic()
        if recv_ts_ms is None:
            recv_ts_ms = int(time.time() * 1000)
        if self._needs_rotation(now_mono):
            if self._fh is not None:
                self.rotate()
            self._open_chunk(now_mono)

        event_type = type(event).__name__
        envelope = {
            "type": event_type,
            "recv_ts_ms": recv_ts_ms,
            "data": _to_jsonable(event),
        }
        line = json.dumps(envelope, separators=(",", ":"), allow_nan=False) + "\n"
        assert self._fh is not None
        self._fh.write(line)

        nbytes = len(line.encode("utf-8"))
        self._file_bytes += nbytes
        self._file_events += 1
        self._total_bytes += nbytes
        self._total_events += 1
        self._window_events += 1
        self._counts[event_type] += 1

        sending_ts_ms = getattr(event, "sending_ts_ms", None)
        if isinstance(sending_ts_ms, int) and sending_ts_ms > 0:
            self._latencies.append(float(recv_ts_ms - sending_ts_ms))

        if (
            self.on_telemetry is not None
            and self.telemetry_interval_s > 0
            and (now_mono - self._window_start_mono) >= self.telemetry_interval_s
        ):
            self.on_telemetry(self.stats(reset_window=True))
        return True

    def stats(self, *, reset_window: bool = False) -> RecorderStats:
        now_mono = time.monotonic()
        total_elapsed = max(now_mono - self._started_mono, 1e-9)
        window_elapsed = max(now_mono - self._window_start_mono, 1e-9)
        lat = sorted(self._latencies)
        result = RecorderStats(
            events_written=self._total_events,
            bytes_written=self._total_bytes,
            files_rotated=self._files_rotated,
            events_by_type=dict(self._counts),
            events_per_sec=self._total_events / total_elapsed,
            window_events_per_sec=self._window_events / window_elapsed,
            latency_samples=len(lat),
            latency_ms_p50=_percentile(lat, 0.50) if lat else None,
            latency_ms_p95=_percentile(lat, 0.95) if lat else None,
            latency_ms_p99=_percentile(lat, 0.99) if lat else None,
            latency_ms_max=lat[-1] if lat else None,
            current_file=str(self._current_path) if self._current_path is not None else None,
        )
        if reset_window:
            self._window_start_mono = now_mono
            self._window_events = 0
        return result
