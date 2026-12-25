from __future__ import annotations

import copy
import json
import subprocess
from types import SimpleNamespace

import pytest

from pmbot import config
from pmbot.execution.brokers import ShadowBroker
from pmbot.ledger.db import Ledger, now
from pmbot.llm.backend import ClaudeCLI, LLMError, LLMResult
from pmbot.llm.pipeline import Forecaster
from pmbot.runner import Runner
from pmbot.universe import Candidate
from test_core import Tape
from test_lp import quote

SCREENED_IN = {"forecastable": True, "rules_clear": True, "information_edge": 3}
RESEARCHED = {"summary": "", "key_facts": [], "resolution": {"already_determined": "no"}}


class FailingModel:
    def __init__(self, fails_at: str, cost_of_failure: float):
        self.fails_at, self.cost_of_failure = fails_at, cost_of_failure
        self.calls: list[str] = []

    def run(self, prompt, schema, model, system, **kwargs) -> LLMResult:
        step = {120: "screen", 900: "research", 600: "forecast"}[kwargs["timeout_s"]]
        self.calls.append(step)
        if step == self.fails_at:
            raise LLMError(f"{step} failed", cost_usd=self.cost_of_failure)
        return LLMResult(SCREENED_IN if step == "screen" else RESEARCHED, 0.02, 1.0, model)


def runner_with(model: FailingModel) -> Runner:
    cfg = config.Config(copy.deepcopy(dict(config.load("config/settings.yaml"))))
    cfg["forecast"]["holdout_fraction"] = 0.0
    ledger = Ledger(":memory:")
    exchange = SimpleNamespace(get=lambda path, **query: {"markets": []})
    return Runner(cfg, ledger=ledger, market_data=exchange, broker=ShadowBroker(ledger, Tape([])), forecaster=Forecaster(model))


def candidate(event: str) -> Candidate:
    return Candidate(event, "Economics", [quote(ticker=f"{event}-1", event_ticker=event, series_ticker=event)], True, 1.0, 10.0)


@pytest.fixture(autouse=True)
def rules_already_attached(monkeypatch):
    monkeypatch.setattr("pmbot.catalog.attach_rules", lambda client, quotes: None)


def test_a_failed_research_call_is_recorded_with_what_it_cost():
    runner = runner_with(FailingModel("research", cost_of_failure=0.30))
    stats = runner.forecast_events([candidate("AAAAAA")])
    [run] = runner.ledger.query("SELECT event_ticker, skipped, cost_usd FROM forecast_runs")
    assert (run["event_ticker"], run["skipped"]) == ("AAAAAA", "error:research failed")
    assert run["cost_usd"] == pytest.approx(0.32)
    assert stats["forecast_cost"] == pytest.approx(0.32)
    [warning] = runner.ledger.query("SELECT detail FROM risk_events WHERE kind='forecast_error'")
    assert warning["detail"] == "AAAAAA: research failed"


@pytest.mark.parametrize("fails_at", ["screen", "research"])
def test_an_event_that_failed_is_not_tried_again_the_next_cycle(fails_at):
    model = FailingModel(fails_at, cost_of_failure=0.0)
    runner = runner_with(model)
    for _ in range(5):
        runner.forecast_events([candidate("AAAAAA")])
    assert model.calls.count(fails_at) == 1


def test_failures_use_forecast_slots_so_an_outage_does_not_run_through_every_event():
    model = FailingModel("research", cost_of_failure=0.0)
    runner = runner_with(model)
    events = [candidate(letter * 6) for letter in "ABCDEFGH"]
    for _ in range(5):
        runner.forecast_events(events)
    assert model.calls.count("research") == runner.cfg.forecast.max_events_per_cycle


def test_failures_stop_at_the_daily_dollar_cap():
    model = FailingModel("research", cost_of_failure=50.0)
    runner = runner_with(model)
    for letter in "ABCD":
        runner.forecast_events([candidate(letter * 6)])
        runner.ledger.execute("UPDATE forecast_runs SET created_ts=?", [now() - 5 * 3600])
    assert model.calls.count("research") == 1


def test_a_failed_ensemble_call_counts_what_it_cost():
    model = FailingModel("forecast", cost_of_failure=0.10)
    result = Forecaster(model, {"ensemble": [["opus", 2]]}).run([quote()])
    assert result.skipped == "forecast:all_samples_failed"
    assert result.cost_usd == pytest.approx(0.02 + 0.02 + 2 * 0.10)


@pytest.mark.parametrize("answer", [
    {"is_error": True, "subtype": "error_max_turns", "total_cost_usd": 0.41},
    {"is_error": False, "subtype": "success", "total_cost_usd": 0.41},
])
def test_the_cost_the_cli_reports_for_a_failed_call_is_kept(tmp_path, monkeypatch, answer):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, json.dumps(answer), ""))
    with pytest.raises(LLMError) as failure:
        ClaudeCLI(workdir=str(tmp_path)).run("hi", {"type": "object"}, "haiku", "sys")
    assert failure.value.cost_usd == pytest.approx(0.41)
