from __future__ import annotations

import asyncio
import json
import sys

import pytest

from pmbot import cli, sbe_live
from pmbot.kalshi.async_exec import DEMO, AsyncKalshiExecutor
from pmbot.kalshi.client import KalshiClient
from pmbot.sbe_demo import SBEDemoGateRunner
from pmbot.sbe_live import LiveSBEConfig
from test_graceful_stop import _pem

SERVICE = ["sbe-live", "--env", "prod", "--i-understand-real-money", "--db", "live.sqlite", "--key-dir", "keys",
           "--subaccount", "1", "--bankroll", "100", "--max-quote", "5", "--no-crypto"]


@pytest.fixture
def started_with(monkeypatch, capsys):
    configs = []

    class Runner:
        def __init__(self, cfg):
            configs.append(cfg)

        async def run(self):
            return {}

        async def run_preflight(self):
            return {}

        async def aclose(self):
            pass

    monkeypatch.setattr(sbe_live, "SBELiveRunner", Runner)

    def start(*args):
        monkeypatch.setattr(sys, "argv", ["pmbot", *args])
        cli.main()
        return configs[-1]
    return start


def test_the_services_command_still_runs_with_crypto_off(started_with):
    cfg = started_with(*SERVICE)
    assert cfg.enable_crypto is False
    assert (cfg.env, cfg.confirm_live, cfg.subaccount, cfg.bankroll_usd, cfg.max_quote_usd) == ("prod", True, 1, 100.0, 5.0)
    assert cfg.enable_lip and cfg.enable_weather


@pytest.mark.parametrize("flags, on", [
    ([], False), (["--no-crypto"], False), (["--crypto"], True), (["--crypto", "--no-crypto"], False), (["--no-crypto", "--crypto"], False),
])
@pytest.mark.parametrize("command", ["sbe-live", "sbe-live-preflight"])
def test_live_crypto_is_on_only_when_asked_for_and_preflight_agrees(started_with, command, flags, on):
    assert started_with(command, *flags).enable_crypto is on


@pytest.mark.parametrize("halted", [None, "drawdown: test"])
@pytest.mark.parametrize("crypto", [True, False])
def test_the_start_up_log_says_whether_crypto_is_on(tmp_path, capsys, monkeypatch, crypto, halted):
    async def no_trading(self, *args):
        return {}

    monkeypatch.setattr(SBEDemoGateRunner, "run", no_trading)
    monkeypatch.setattr(sbe_live.SBELiveRunner, "_run_halted_monitor", no_trading)
    monkeypatch.setattr(sbe_live.SBELiveRunner, "init_shard_order_groups", no_trading)
    live = sbe_live.SBELiveRunner(
        LiveSBEConfig(env="demo", db_path=str(tmp_path / "live.sqlite"), enable_crypto=crypto),
        sync_client=KalshiClient(DEMO), executor=AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=_pem()))
    if halted:
        live.risk.halt(halted)
    asyncio.run(live.run())
    start = json.loads(capsys.readouterr().out.splitlines()[0])["sbe_live_start"]
    assert start["engines_enabled"] == {"weather": True, "lip": True, "crypto": crypto, "rfq": False}


def test_live_settings_leave_crypto_off_for_every_other_caller():
    assert LiveSBEConfig().enable_crypto is False
