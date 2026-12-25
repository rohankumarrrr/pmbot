from __future__ import annotations

import asyncio
import re
import signal
from pathlib import Path

import httpx
import pytest

from pmbot import sbe_demo
from pmbot.kalshi.async_exec import DEMO
from pmbot.kalshi.client import KalshiClient
from pmbot.sbe_live import LiveSBEConfig, SBELiveRunner
from test_graceful_stop import FakeExchange, SilentStream, _add_resting, _executor, _pem, _until, _with_offline_reads

DESIGN = Path(__file__).parent.parent / "docs" / "DESIGN.md"
CLOSING_DOWN_S = 10.0


class LoopThatSkipsWaiting(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.skipped_s = 0.0
        really_wait = self._selector.select

        def select(timeout=None):
            events = really_wait(timeout if timeout is None else min(timeout, 0.002))
            if not events and timeout:
                self.skipped_s += timeout
            return events

        self._selector.select = select

    def time(self) -> float:
        return super().time() + self.skipped_s


class StopTrouble(FakeExchange):
    def __init__(self, trouble: str) -> None:
        super().__init__()
        self.trouble = trouble
        self.started = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.started:
            self.calls.append((request.method, request.url.path))
            if self.trouble == "unreachable":
                raise httpx.ConnectError("no route", request=request)
            await asyncio.sleep(86400)
        return await super().__call__(request)


def documented_stop_timeout_s() -> float:
    [seconds] = set(re.findall(r"TimeoutStopSec=(\d+)", DESIGN.read_text()))
    return float(seconds)


@pytest.mark.parametrize("trouble", ["never answers", "unreachable"])
def test_the_longest_stop_fits_in_the_documented_service_timeout(tmp_path, monkeypatch, trouble):
    monkeypatch.setattr(sbe_demo, "KalshiSBEStream", SilentStream)
    exchange, pem = StopTrouble(trouble), _pem()

    async def scenario() -> float:
        live = SBELiveRunner(
            LiveSBEConfig(env="demo", db_path=str(tmp_path / "live.sqlite"), bankroll_usd=250.0, enable_weather=False),
            sync_client=KalshiClient(DEMO, key_id="k", private_key_pem=pem),
            executor=_executor(exchange, pem),
        )
        built: list[sbe_demo.SBEDemoGateRunner] = []
        build = live.build_execution_runner

        def build_with_offline_reads() -> sbe_demo.SBEDemoGateRunner:
            built.append(_with_offline_reads(build()))
            built[0].cfg.enable_crypto = False
            return built[0]

        live.build_execution_runner = build_with_offline_reads
        task = asyncio.create_task(live.run())
        await _until(lambda: built and built[0]._main_ws is not None and built[0]._main_ws.connected)
        _add_resting(built[0], exchange, 60)
        exchange.started = True
        clock = asyncio.get_running_loop().time
        asked = clock()
        signal.raise_signal(signal.SIGTERM)
        await task
        return clock() - asked

    took_s = asyncio.run(scenario(), loop_factory=LoopThatSkipsWaiting)
    assert exchange.sent_cancels() and took_s >= sbe_demo.MAX_STOP_CANCEL_S
    assert took_s + CLOSING_DOWN_S <= documented_stop_timeout_s()
