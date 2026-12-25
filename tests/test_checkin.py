import importlib.util
import io
import json
import sys
import time
import types
from pathlib import Path

import pytest

from pmbot.ledger.db import Ledger

DAY = 86400


def script(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_script", Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "ledger.sqlite")


@pytest.fixture
def check_in(tmp_path, monkeypatch, capsys, ledger):
    def run() -> str:
        mod = script("checkin")
        cfg = types.SimpleNamespace(ledger_path=tmp_path / "ledger.sqlite", mode="shadow", risk=types.SimpleNamespace(max_orders_per_hour=60))
        monkeypatch.setattr(mod, "config", types.SimpleNamespace(load=lambda path: cfg))
        monkeypatch.setattr(mod, "running", lambda pattern: True)
        monkeypatch.setattr(mod, "lp_report", lambda ledger, mode: {})
        monkeypatch.setattr(mod, "STATE", tmp_path / "checkin_state.json")
        capsys.readouterr()
        mod.main(["twin"])
        return capsys.readouterr().out
    return run


def last_reward_step_and_equity_point(ledger: Ledger, step_ago: int, equity_ago: int) -> None:
    now = int(time.time())
    ledger.set_state("lp_last_step:shadow", now - step_ago)
    ledger.insert("equity_history", {"mode": "shadow", "ts": now - equity_ago, "cash": 100.0, "positions_value": 0.0, "equity": 100.0})


@pytest.mark.parametrize("halted, equity_ago, minutes, stuck", [
    ("drawdown: test", 120, 2, False),
    ("drawdown: test", DAY, 1440, True),
    (None, 120, 2880, True),
])
def test_a_halted_bot_is_stuck_only_when_it_stops_cycling(ledger, check_in, halted, equity_ago, minutes, stuck):
    last_reward_step_and_equity_point(ledger, 2 * DAY, equity_ago)
    if halted:
        ledger.set_state("halted:shadow", halted)
    bot = json.loads(check_in())["bots"]["twin"]
    assert bot["minutes_since_last_cycle"] == pytest.approx(minutes, abs=0.5)
    assert bot["stuck"] is stuck


def test_brief_counts_every_risk_event_since_the_last_check_in(ledger, check_in, monkeypatch, capsys):
    ledger.risk_event("halt", "drawdown: test")
    for _ in range(40):
        ledger.risk_event("cancel_all", "halted")
    monkeypatch.setattr(sys, "stdin", io.StringIO(check_in()))
    script("brief").checkin()
    printed = capsys.readouterr().out
    assert "risk events: {'cancel_all': 40, 'halt': 1} | latest: halted" in printed
