import runpy
import sys
import time
import types
from pathlib import Path

import httpx
import pandas as pd
import pytest

import pmbot.kalshi
import pmbot.llm.pipeline
from pmbot.kalshi.client import KalshiClient
from test_halted_cycle import A, DAY, PAYS, T0, Exchange, iso

REPO = Path(__file__).resolve().parents[1]


class PublicApi(Exchange):
    def handler(self, req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/series"):
            self.requests.append(req.url)
            return httpx.Response(200, json={"series": [
                {"ticker": m["event_ticker"].split("-")[0], "category": "Economics", "fee_type": "quadratic", "fee_multiplier": 1.0}
                for m in self.markets.values()]})
        if req.url.path.endswith("/incentive_programs"):
            self.requests.append(req.url)
            second = req.url.params.get("cursor") == "2"
            return httpx.Response(200, json={"next_cursor": "" if second else "2", "incentive_programs": [
                {"market_ticker": PAYS if second else A, "series_ticker": "PAYSREWD" if second else "HELDAAAA",
                 "incentive_type": "liquidity", "start_date": iso(T0 - DAY), "end_date": iso(T0 + 9 * DAY),
                 "period_reward": 10_000_000, "target_size_fp": "1000.00", "discount_factor_bps": 5000}]})
        return super().handler(req)


@pytest.fixture
def api(tmp_path, monkeypatch):
    exchange = PublicApi()
    for m in exchange.markets.values():
        m["rules_primary"] = f"Rules of {m['ticker']}."
    monkeypatch.setattr(pmbot.kalshi, "KalshiClient", lambda **kw: KalshiClient(
        "https://fake.exchange", max_rps=1e9, transport=httpx.MockTransport(exchange.handler)))
    monkeypatch.setattr(time, "time", lambda: T0)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(REPO / "research"))
    (tmp_path / "config").symlink_to(REPO / "config")
    return exchange


@pytest.fixture
def run(monkeypatch, capsys):
    def script(name: str, *args: str) -> str:
        monkeypatch.setattr(sys, "argv", [name, *args])
        runpy.run_path(str(REPO / "research" / name), run_name="__main__")
        return capsys.readouterr().out
    return script


def test_reward_yields_are_worked_out_from_a_fresh_clone(api, run):
    assert "2 programs on 2 markets; 2 order books fetched" in run("lip_yield.py")
    assert set(pd.read_parquet("research/out/lip_yield.parquet")["ticker"]) == {A, PAYS}
    asked = len(api.requests)
    run("lip_yield.py", "100")
    assert len(api.requests) == asked
    run("lip_yield.py", "100", "--refresh")
    assert len(api.requests) == 2 * asked


@pytest.mark.parametrize("args", [(), ("--live",)])
def test_reward_quotes_are_ranked_from_a_fresh_clone(api, run, args):
    assert "eligible side quotes" in run("lp_scan.py", *args)
    assert PAYS in set(pd.read_parquet("research/out/lp_scan.parquet")["ticker"])


def test_forecast_trial_reads_the_rules_from_a_fresh_clone(api, run, monkeypatch):
    seen = []

    def forecast(quotes):
        seen.extend(q.rules for q in quotes)
        return types.SimpleNamespace(cost_usd=0.0, skipped="test", screen={}, dossier=None, samples=[],
                                     median=lambda ticker: None, spread=lambda ticker: 0.0)
    monkeypatch.setattr(pmbot.llm.pipeline, "Forecaster", lambda config: types.SimpleNamespace(run=forecast))
    run("try_forecast.py", "OTHER001-1")
    assert seen == ["Rules of OTHER001-1-X."]


def test_trade_study_loads_the_trade_sample_from_a_fresh_clone(api, monkeypatch, tmp_path):
    out = tmp_path / "research" / "out"
    out.mkdir(parents=True)
    tickers = [f"PAYSREWD-{i}-P" for i in range(40)]
    pd.DataFrame([{"trade_id": f"t{i}", "ticker": t, "yes_price_dollars": "0.4000", "count_fp": "10.00",
                   "created_time": "2026-08-01T00:00:00.000000Z", "is_block_trade": False,
                   "taker_outcome_side": "yes"} for i, t in enumerate(tickers)]).to_parquet(out / "trades_sample.parquet")
    pd.DataFrame([{"ticker": t, "event_ticker": t[:-2], "result": "yes" if i % 2 else "no", "open_time": "2026-07-01T00:00:00Z",
                   "close_time": "2026-09-01T00:00:00Z"} for i, t in enumerate(tickers)]).to_parquet(out / "markets_sample.parquet")
    monkeypatch.setattr(sys, "argv", ["analyze_trades.py"])
    trades = runpy.run_path(str(REPO / "research" / "analyze_trades.py"))["load"]()
    assert len(trades) == 40 and set(trades["category"]) == {"Economics"}
