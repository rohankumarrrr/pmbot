from __future__ import annotations

import json
import mimetypes
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .collectors import (
    MarketMetaCache,
    collect_gates_and_research,
    collect_live_remote,
    collect_rest_fleet,
    collect_sbe_demo,
    collect_sbe_engines,
    collect_sbe_live,
    collect_sbe_fast,
)
from .shadow_totals import ShadowTotals

STATIC_DIR = Path(__file__).resolve().parent / "static"


class DashboardStore:
    def __init__(
        self,
        root_dir: str | Path = ".",
        *,
        sbe_db: str | Path | None = None,
        tape_dir: str | Path | None = None,
        logs_dir: str | Path | None = None,
        fast_interval_s: float = 2.0,
        full_interval_s: float = 15.0,
        live_interval_s: float = 120.0,
        allow_ssh: bool = True,
        market_cache: MarketMetaCache | None = None,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.sbe_db = Path(sbe_db) if sbe_db is not None else self.root_dir / "data" / "sbe_shadow.sqlite"
        self.tape_dir = Path(tape_dir) if tape_dir is not None else self.root_dir / "data" / "tape"
        self.logs_dir = Path(logs_dir) if logs_dir is not None else self.root_dir / "logs"
        self.fast_interval_s = fast_interval_s
        self.full_interval_s = full_interval_s
        self.live_interval_s = live_interval_s
        self.allow_ssh = allow_ssh
        self.market_cache = market_cache or MarketMetaCache()
        self.shadow_totals = ShadowTotals()

        self.started_ts = time.time()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

        self._live_snapshot: dict[str, Any] = collect_live_remote(self.root_dir, allow_ssh=False)
        self._pulse: dict[str, Any] = {}
        self._pulse_bytes: bytes = b"{}"
        self._pulse_seq: int = 0
        self._snapshot: dict[str, Any] = {}
        self._snapshot_bytes: bytes = b"{}"
        self._snapshot_seq: int = 0
        self._last_error: str | None = None
        self._sse_clients: int = 0

    def refresh_pulse(self) -> dict[str, Any]:
        data = collect_sbe_fast(self.sbe_db, self.tape_dir, self.logs_dir)
        raw = json.dumps(data, separators=(",", ":"), default=str).encode("utf-8")
        with self._cond:
            self._pulse = data
            self._pulse_bytes = raw
            self._pulse_seq += 1
            self._cond.notify_all()
        return data

    def refresh_full(self) -> dict[str, Any]:
        with self._lock:
            live_snap = dict(self._live_snapshot)
            pulse = dict(self._pulse) if self._pulse else None
        if pulse is None:
            pulse = self.refresh_pulse()
        engines = collect_sbe_engines(self.sbe_db, self.tape_dir, self.market_cache, self.shadow_totals)
        sbe_demo = collect_sbe_demo(self.root_dir)
        fleet = collect_rest_fleet(self.root_dir, live_snapshot=live_snap)
        fleet["sbe_live"] = collect_sbe_live(self.root_dir, market_cache=self.market_cache)
        gates_research = collect_gates_and_research(self.root_dir, engines, fleet, sbe_demo=sbe_demo)
        snap = {
            "generated_ts": time.time(),
            "readonly_db": True,
            "pulse": pulse,
            "sbe": engines,
            "sbe_demo": sbe_demo,
            "fleet": fleet,
            "gates": gates_research["gates"],
            "experiments": gates_research["experiments"],
            "research": gates_research["research"],
        }
        raw = json.dumps(snap, separators=(",", ":"), default=str).encode("utf-8")
        with self._cond:
            self._snapshot = snap
            self._snapshot_bytes = raw
            self._snapshot_seq += 1
            self._cond.notify_all()
        return snap

    def refresh_live(self) -> dict[str, Any]:
        live_snap = collect_live_remote(self.root_dir, allow_ssh=self.allow_ssh)
        with self._lock:
            self._live_snapshot = live_snap
        return live_snap

    def _run_loop(self, interval_s: float, fn, name: str) -> None:
        while not self._stop.is_set():
            try:
                fn()
            except Exception as exc:
                with self._cond:
                    self._last_error = f"{name}: {exc!r}"
                    self._cond.notify_all()
            self._stop.wait(interval_s)

    def _refresh_full_after_first_pulse(self) -> None:
        with self._cond:
            self._cond.wait_for(lambda: self._pulse_seq or self._last_error or self._stop.is_set())
        if not self._stop.is_set():
            self.refresh_full()

    def start(self, *, wait_for_data: bool = True) -> None:
        self._stop.clear()
        if wait_for_data:
            self.refresh_pulse()
            self.refresh_full()
        specs = [
            ("pulse", self.fast_interval_s, self.refresh_pulse),
            ("full", self.full_interval_s, self._refresh_full_after_first_pulse),
        ]
        if self.allow_ssh:
            specs.append(("live", self.live_interval_s, self.refresh_live))
        for name, interval_s, fn in specs:
            th = threading.Thread(
                target=self._run_loop,
                args=(interval_s, fn, name),
                name=f"pmbot-dash-{name}",
                daemon=True,
            )
            th.start()
            self._threads.append(th)

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        deadline = time.monotonic() + 2.0
        for th in self._threads:
            th.join(timeout=max(0.0, deadline - time.monotonic()))
        self._threads.clear()

    def get_pulse_bytes(self) -> tuple[int, bytes]:
        with self._lock:
            return self._pulse_seq, self._pulse_bytes

    def get_snapshot_bytes(self) -> tuple[int, bytes]:
        with self._lock:
            return self._snapshot_seq, self._snapshot_bytes

    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": "ok" if self._snapshot_seq else "starting",
                "readonly_db": True,
                "uptime_s": round(time.time() - self.started_ts, 1),
                "pulse_seq": self._pulse_seq,
                "snapshot_seq": self._snapshot_seq,
                "sse_clients": self._sse_clients,
                "last_error": self._last_error,
            }

    def wait_for_update(self, last_pulse: int, last_snapshot: int, timeout_s: float = 15.0) -> tuple[int, bytes | None, int, bytes | None, bool]:
        with self._cond:
            if not self._stop.is_set() and self._pulse_seq == last_pulse and self._snapshot_seq == last_snapshot:
                self._cond.wait(timeout=timeout_s)
            p_bytes = self._pulse_bytes if self._pulse_seq != last_pulse else None
            s_bytes = self._snapshot_bytes if self._snapshot_seq != last_snapshot else None
            return self._pulse_seq, p_bytes, self._snapshot_seq, s_bytes, self._stop.is_set()

    def adjust_sse_clients(self, delta: int) -> None:
        with self._lock:
            self._sse_clients = max(0, self._sse_clients + delta)


class DashboardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: DashboardStore,
        static_dir: Path = STATIC_DIR,
    ) -> None:
        self.store = store
        self.static_dir = static_dir.resolve()
        super().__init__(server_address, DashboardRequestHandler)


class DashboardRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        *,
        status: int = HTTPStatus.OK,
        cache_control: str = "no-cache",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _health_bytes(self) -> bytes:
        store: DashboardStore = self.server.store  # type: ignore[attr-defined]
        return json.dumps(store.health(), separators=(",", ":")).encode("utf-8")

    def _send_collected(self, seq: int, body: bytes) -> None:
        if seq:
            self._send_bytes(body, "application/json; charset=utf-8")
        else:
            self._send_bytes(self._health_bytes(), "application/json; charset=utf-8", status=HTTPStatus.SERVICE_UNAVAILABLE)

    def _serve_static(self, rel_path: str) -> None:
        static_dir: Path = self.server.static_dir  # type: ignore[attr-defined]
        candidate = (static_dir / rel_path).resolve()
        if not candidate.is_relative_to(static_dir) or not candidate.is_file():
            self._send_bytes(b'{"error":"not_found"}', "application/json", status=HTTPStatus.NOT_FOUND)
            return
        mime, _ = mimetypes.guess_type(str(candidate))
        if candidate.suffix == ".js":
            mime = "application/javascript; charset=utf-8"
        elif candidate.suffix == ".css":
            mime = "text/css; charset=utf-8"
        elif candidate.suffix == ".html":
            mime = "text/html; charset=utf-8"
        elif candidate.suffix == ".webmanifest":
            mime = "application/manifest+json"
        cache = "public, max-age=86400" if "lightweight-charts" in candidate.name else "no-cache"
        self._send_bytes(candidate.read_bytes(), mime or "application/octet-stream", cache_control=cache)

    def _serve_sse(self) -> None:
        store: DashboardStore = self.server.store  # type: ignore[attr-defined]
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        store.adjust_sse_clients(1)
        try:
            p_seq, p_bytes = store.get_pulse_bytes()
            s_seq, s_bytes = store.get_snapshot_bytes()
            self.wfile.write(b"retry: 3000\n\n")
            if s_seq:
                self.wfile.write(b"event: snapshot\ndata: " + s_bytes + b"\n\n")
            else:
                self.wfile.write(b"event: starting\ndata: " + self._health_bytes() + b"\n\n")
            if p_seq:
                self.wfile.write(b"event: pulse\ndata: " + p_bytes + b"\n\n")
            self.wfile.flush()
            while True:
                p_seq, new_p, s_seq, new_s, stopped = store.wait_for_update(p_seq, s_seq, timeout_s=15.0)
                if stopped:
                    break
                if new_s is not None:
                    self.wfile.write(b"event: snapshot\ndata: " + new_s + b"\n\n")
                elif not s_seq:
                    self.wfile.write(b"event: starting\ndata: " + self._health_bytes() + b"\n\n")
                if new_p is not None:
                    self.wfile.write(b"event: pulse\ndata: " + new_p + b"\n\n")
                if new_s is None and new_p is None:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            store.adjust_sse_clients(-1)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        store: DashboardStore = self.server.store  # type: ignore[attr-defined]
        if path in ("/", "/index.html"):
            self._serve_static("index.html")
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/") :])
            return
        if path == "/api/health":
            self._send_bytes(self._health_bytes(), "application/json; charset=utf-8")
            return
        if path == "/api/pulse":
            self._send_collected(*store.get_pulse_bytes())
            return
        if path == "/api/snapshot":
            self._send_collected(*store.get_snapshot_bytes())
            return
        if path == "/api/stream":
            self._serve_sse()
            return
        self._send_bytes(b'{"error":"not_found"}', "application/json", status=HTTPStatus.NOT_FOUND)


def run_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    root_dir: str | Path = ".",
    sbe_db: str | Path | None = None,
    tape_dir: str | Path | None = None,
    logs_dir: str | Path | None = None,
    fast_interval_s: float = 2.0,
    full_interval_s: float = 15.0,
    allow_ssh: bool = True,
) -> None:
    store = DashboardStore(
        root_dir=root_dir,
        sbe_db=sbe_db,
        tape_dir=tape_dir,
        logs_dir=logs_dir,
        fast_interval_s=fast_interval_s,
        full_interval_s=full_interval_s,
        allow_ssh=allow_ssh,
    )
    httpd = DashboardHTTPServer((host, port), store)
    store.start(wait_for_data=False)
    print(json.dumps({"pmbot_dashboard": "listening", "host": host, "port": port, "readonly_db": True}), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
        store.stop()
