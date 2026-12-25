from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot import cli, sbe_demo
from pmbot.kalshi.async_exec import DEMO, AsyncKalshiExecutor
from pmbot.kalshi.client import KalshiClient
from pmbot.lp import Program
from pmbot.sbe_demo import SBEDemoGateRunner
from pmbot.sbe_live import LiveRiskGuard, LiveSBEConfig, SBELiveRunner
from pmbot.sbe_shield import SnapshotBookView
from test_graceful_stop import SilentStream

MARKET = {"ticker": "MKT-A", "status": "active", "yes_bid_dollars": "0.3900", "yes_ask_dollars": "0.4100"}


class Exchange:
    def __init__(self):
        self.groups: dict[str, int] = {}
        self.deleted: set[str] = set()
        self.orders: list[dict] = []
        self.refuse_group_on: set[int] = set()
        self.no_group_id_on: set[int] = set()
        self.on_group_create = lambda: None
        self.refuse_cancels = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, json.loads(request.content or b"{}")
        if path.endswith("/order_groups/create"):
            shard = body.get("exchange_index", 0)
            self.on_group_create()
            if shard in self.refuse_group_on:
                return httpx.Response(503, json={"error": {"code": "unavailable"}})
            if shard in self.no_group_id_on:
                return httpx.Response(201, json={})
            gid = f"og-{len(self.groups) + 1}"
            self.groups[gid] = shard
            return httpx.Response(201, json={"order_group_id": gid})
        if request.method == "DELETE" and "/order_groups/" in path:
            self.deleted.add(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={})
        if request.method == "DELETE" and self.refuse_cancels:
            refused = [{"order_id": o["order_id"], "error": {"code": "service_unavailable"}} for o in body["orders"]]
            return httpx.Response(200, json={"orders": refused})
        if request.method == "POST" and path.endswith("/portfolio/events/orders"):
            self.orders.append(body)
            return httpx.Response(201, json={"order": {"order_id": f"ex-{len(self.orders)}", "status": "resting"}})
        if path.endswith("/markets"):
            return httpx.Response(200, json={"markets": [MARKET]})
        return httpx.Response(200, json={"orders": []})

    def live_group(self, shard: int) -> str:
        return next(g for g, s in self.groups.items() if s == shard and g not in self.deleted)


@pytest.fixture(autouse=True)
def no_real_streams(monkeypatch):
    monkeypatch.setattr(sbe_demo, "KalshiSBEStream", SilentStream)


@pytest.fixture
def exchange():
    return Exchange()


@pytest.fixture
def live(tmp_path, exchange):
    pem = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    transport = httpx.MockTransport(exchange.handler)
    runner = SBELiveRunner(
        LiveSBEConfig(env="demo", db_path=str(tmp_path / "live.sqlite"), bankroll_usd=500.0, enable_crypto=True),
        sync_client=KalshiClient(DEMO, key_id="k", private_key_pem=pem, transport=transport),
        executor=AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=transport),
    )
    runner.risk.evaluate_equity = lambda **_: runner.risk.halted_reason
    return runner


def on_exchange(engine, positions):
    engine._reconcile_sync = lambda _min_ts: (set(), {}, {0: 500.0, 2: 500.0}, [], positions)


async def trading_engine(live):
    await live.init_shard_order_groups()
    engine = live.build_execution_runner()
    engine._shard_balances = {0: 500.0, 2: 500.0}
    on_exchange(engine, {})
    await engine._init_order_group()
    return engine


async def quote(engine, shard=0):
    return await engine._place_live_order(
        engine="lip", ticker="MKT-A", side="yes", price=0.40, contracts=5, exchange_index=shard)


def test_a_resume_without_a_restart_quotes_under_new_groups(live, exchange):
    async def scenario():
        engine = await trading_engine(live)
        assert await quote(engine) and await quote(engine, shard=2)
        live.risk.halt("reconcile_drift")
        await engine._reconcile_once()
        assert exchange.deleted == {"og-1", "og-2"} and not engine.live_orders
        exchange.orders.clear()

        live.risk.resume()
        await quote(engine)
        await quote(engine, shard=2)
        assert [o.get("order_group_id") for o in exchange.orders] == []

        await engine._reconcile_once()
        assert await quote(engine) and await quote(engine, shard=2)
        assert [o["order_group_id"] for o in exchange.orders] == [exchange.live_group(0), exchange.live_group(2)]
        await live.aclose()
    asyncio.run(scenario())


def test_nothing_is_sent_after_a_resume_until_the_new_group_exists(live, exchange):
    async def scenario():
        engine = await trading_engine(live)
        live.risk.halt("reconcile_drift")
        await engine._reconcile_once()
        live.risk.resume()
        exchange.refuse_group_on = {0, 2}
        await engine._reconcile_once()
        assert await quote(engine) is None and exchange.orders == []

        exchange.refuse_group_on = {2}
        await engine._reconcile_once()
        assert await quote(engine) and await quote(engine, shard=2) is None
        assert [o["order_group_id"] for o in exchange.orders] == [exchange.live_group(0)]
        await live.aclose()
    asyncio.run(scenario())


def test_a_resume_waits_until_the_halts_cancels_are_confirmed(live, exchange):
    async def scenario():
        engine = await trading_engine(live)
        assert await quote(engine)
        exchange.refuse_cancels = True
        live.risk.halt("reconcile_drift")
        await engine._reconcile_once()
        live.risk.resume()
        await engine._reconcile_once()
        assert len(engine.live_orders) == 1 and await quote(engine) is None

        exchange.refuse_cancels = False
        await engine._reconcile_once()
        assert not engine.live_orders and not engine._pending_cancel_cids
        assert await quote(engine)
        await live.aclose()
    asyncio.run(scenario())


def test_a_second_halt_wipes_the_new_groups_too(live, exchange):
    async def scenario():
        engine = await trading_engine(live)
        for _ in range(2):
            live.risk.halt("reconcile_drift")
            await engine._reconcile_once()
            assert set(exchange.groups) == exchange.deleted
            live.risk.resume()
            await engine._reconcile_once()
            assert await quote(engine)
        assert len(exchange.groups) == 6
        await live.aclose()
    asyncio.run(scenario())


def test_orders_cancelled_by_a_halt_earn_no_more_estimated_rewards(live, exchange):
    async def scenario():
        engine = await trading_engine(live)
        order = await quote(engine)
        start = order.placed_ts
        engine.shield.set_program(Program("MKT-A", "MKT", 100.0, 100.0, 0.5, start - 60.0, start + 86400.0))
        book = SnapshotBookView([(0.40, 500.0)], [(0.59, 500.0)])
        engine.shield.on_book_update("MKT-A", book, now=start)
        live.risk.halt("reconcile_drift")
        await engine._reconcile_once()
        earned = engine.shield.accrual.total_accrued()
        engine.shield.on_book_update("MKT-A", book, now=start + 3600.0)
        engine.shield.on_book_update("MKT-A", book, now=start + 7200.0)
        assert engine.shield.accrual.total_accrued() == earned
        await live.aclose()
    asyncio.run(scenario())


def test_a_shard_whose_group_failed_to_open_gets_no_orders(live, exchange, capsys):
    async def scenario():
        exchange.refuse_group_on = {2}
        engine = await trading_engine(live)
        assert await quote(engine, shard=2) is None and exchange.orders == []
        assert await quote(engine)
        await live.aclose()
    asyncio.run(scenario())
    problem = json.loads(capsys.readouterr().out)["sbe_live_order_group_error"]
    assert problem["exchange_index"] == 2 and "503" in problem["error"]


def test_a_shard_whose_group_failed_to_open_trades_after_the_next_check_opens_it(live, exchange):
    async def scenario():
        exchange.refuse_group_on = {2}
        engine = await trading_engine(live)
        await engine._reconcile_once()
        assert await quote(engine, shard=2) is None
        exchange.refuse_group_on = set()
        await engine._reconcile_once()
        assert await quote(engine) and await quote(engine, shard=2)
        assert [o["order_group_id"] for o in exchange.orders] == [exchange.live_group(0), exchange.live_group(2)]
        await engine._reconcile_once()
        assert sorted(exchange.groups.values()) == [0, 2] and not exchange.deleted
        await live.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("stop_arrives, opened", [("while the check reads", 0), ("while the first group opens", 1)])
def test_a_stop_during_the_check_after_a_resume_opens_no_more_groups(live, exchange, stop_arrives, opened):
    async def scenario():
        engine = await trading_engine(live)
        live.risk.halt("reconcile_drift")
        await engine._reconcile_once()
        live.risk.resume()
        before = len(exchange.groups)

        def stop():
            engine._stopping = True

        if stop_arrives == "while the check reads":
            engine._reconcile_sync = lambda _min_ts: (stop(), set(), {}, {0: 500.0, 2: 500.0}, [], {})[1:]
        else:
            exchange.on_group_create = stop
        await engine._reconcile_once()
        assert len(exchange.groups) == before + opened
        await engine._delete_order_groups()
        assert set(exchange.groups) == exchange.deleted
        await live.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("answers_without_an_id", [{0}, {0, 2}])
def test_live_does_not_start_when_shard_0_gets_no_group_id(live, exchange, answers_without_an_id):
    async def scenario():
        exchange.no_group_id_on = answers_without_an_id
        live.cfg.duration_s = 0.2
        with pytest.raises(RuntimeError, match="no id"):
            await live.run()
    asyncio.run(scenario())
    assert exchange.orders == []


def test_live_sends_nothing_when_no_group_exists(live, exchange):
    async def scenario():
        engine = live.build_execution_runner()
        exchange.no_group_id_on = {0}
        await engine._init_order_group()
        assert await quote(engine) is None and await quote(engine, shard=2) is None
        assert exchange.orders == []
        await live.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("halted_at_start", [True, False])
def test_the_resume_command_says_whether_a_restart_is_needed(live, exchange, capsys, monkeypatch, halted_at_start):
    async def scenario():
        if halted_at_start:
            live.risk.halt("daily_loss")
        monkeypatch.setattr(SBEDemoGateRunner, "run", lambda self: asyncio.sleep(0, {}))
        monkeypatch.setattr(SBEDemoGateRunner, "_reconcile_once", lambda self: asyncio.sleep(0))
        live.cfg.duration_s = 0.01
        await live.run()
    asyncio.run(scenario())
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["pmbot", "sbe-live-resume", "--db", live.cfg.db_path, "--bankroll", "500"])
    cli.main()
    answer = json.loads(capsys.readouterr().out)
    assert answer["halted_reason"] is None
    assert answer["restart_to_trade"] is halted_at_start
    assert ("Restart" in answer["next_step"]) is halted_at_start


@pytest.mark.parametrize("equity, limit", [(380.0, "drawdown"), (450.0, "daily_loss")])
def test_the_resume_command_says_an_equity_halt_returns_while_equity_is_below_the_floor(
    tmp_path, capsys, monkeypatch, equity, limit
):
    db = str(tmp_path / "live.sqlite")
    guard = LiveRiskGuard(db, initial_bankroll_usd=500.0)

    def check(shard0_cash_usd):
        return guard.evaluate_equity(shard0_cash_usd=shard0_cash_usd, shard2_cash_usd=0.0, positions_marked_usd=0.0)

    assert check(500.0) is None
    halted_by = check(equity)
    assert halted_by.startswith(limit)
    monkeypatch.setattr(sys, "argv", ["pmbot", "sbe-live-resume", "--db", db, "--bankroll", "500"])
    cli.main()
    answer = json.loads(capsys.readouterr().out)
    assert answer["was_halted_by"] == halted_by
    assert "below the drawdown or daily-loss floor, the next check halts it again" in answer["next_step"]
    assert check(equity) == halted_by
    guard.close()


def test_a_bot_started_halted_places_nothing_after_a_resume(live, exchange, capsys):
    build = live.build_execution_runner

    def holding_a_position(**kwargs):
        engine = build(**kwargs)
        engine.net_positions["MKT-A"] = 5.0
        on_exchange(engine, {"MKT-A": 5.0})
        engine.cfg.reconcile_s = 0.02
        return engine

    async def scenario():
        live.risk.halt("daily_loss")
        live.build_execution_runner = holding_a_position
        live.cfg.duration_s = 0.3
        asyncio.get_running_loop().call_later(0.1, live.risk.resume)
        await live.run()
    asyncio.run(scenario())
    assert exchange.orders == []
    beats = [json.loads(line)["sbe_live_halted_heartbeat"] for line in capsys.readouterr().out.splitlines() if "heartbeat" in line]
    assert beats[0]["halted_reason"] == "daily_loss" and not beats[0]["restart_to_trade"]
    assert beats[-1]["halted_reason"] is None and beats[-1]["restart_to_trade"]
