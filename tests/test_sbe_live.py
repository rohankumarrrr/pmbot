from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot.kalshi.async_exec import AsyncKalshiExecutor, DEMO, PROD
from pmbot.kalshi.client import KalshiClient
from pmbot.sbe_live import (
    LiveRiskGuard,
    LiveSBEConfig,
    SBELiveRunner,
    sbe_live_status,
)


def _pem() -> bytes:
    priv = Ed25519PrivateKey.generate()
    return priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def test_sbe_live_refuses_prod_without_explicit_confirmation_and_bankroll_cap(tmp_path):
    pem = _pem()
    sc = KalshiClient(PROD, key_id="k", private_key_pem=pem)
    ex = AsyncKalshiExecutor(PROD, key_id="k", private_key_pem=pem)
    try:
        with pytest.raises(PermissionError, match="confirm_live=True"):
            SBELiveRunner(
                LiveSBEConfig(env="prod", confirm_live=False, db_path=str(tmp_path / "l1.sqlite"), bankroll_usd=500.0),
                sync_client=sc,
                executor=ex,
            )
        with pytest.raises(ValueError, match="Gate 2 bankroll_usd"):
            SBELiveRunner(
                LiveSBEConfig(env="prod", confirm_live=True, db_path=str(tmp_path / "l2.sqlite"), bankroll_usd=5000.0),
                sync_client=sc,
                executor=ex,
            )
    finally:
        asyncio.run(ex.aclose())
        sc.close()


def test_live_risk_guard_drawdown_daily_loss_drift_and_restart_persistence(tmp_path):
    db = tmp_path / "risk.sqlite"
    g = LiveRiskGuard(db, initial_bankroll_usd=500.0, max_drawdown=0.20, daily_loss_limit=0.08, max_consecutive_drift=2)
    try:
        # Equity grows to $550 -> peak updates to $550, floor = $440, day floor (8%) = $460
        assert g.evaluate_equity(shard0_cash_usd=450.0, shard2_cash_usd=50.0, positions_marked_usd=50.0, now_ts=1_700_000_000.0) is None
        assert g.peak_equity_usd == pytest.approx(550.0)

        # Single reconcile drift does NOT halt (streak=1 < 2), zero clears streak
        assert g.record_reconcile_drift(3, ts=1_700_000_060.0) is None
        assert g.consecutive_drift == 1
        assert g.record_reconcile_drift(0, ts=1_700_000_120.0) is None
        assert g.consecutive_drift == 0

        # Two consecutive drifts trip durable halt
        assert g.record_reconcile_drift(1, ts=1_700_000_180.0) is None
        reason = g.record_reconcile_drift(2, ts=1_700_000_240.0)
        assert reason is not None and "reconcile_drift" in reason
    finally:
        g.close()

    # Restart persistence: fresh guard still reports halted_reason
    g2 = LiveRiskGuard(db, initial_bankroll_usd=500.0, max_drawdown=0.20, daily_loss_limit=0.08, max_consecutive_drift=2)
    try:
        assert g2.halted_reason is not None and "reconcile_drift" in g2.halted_reason
        g2.resume(why="verified_reconcile")
        assert g2.halted_reason is None

        # Next UTC day: daily loss > 8% trips daily_loss halt
        day2 = 1_700_000_000.0 + 90_000.0
        assert g2.evaluate_equity(shard0_cash_usd=500.0, shard2_cash_usd=0.0, positions_marked_usd=0.0, now_ts=day2) is None
        dl = g2.evaluate_equity(shard0_cash_usd=455.0, shard2_cash_usd=0.0, positions_marked_usd=0.0, now_ts=day2 + 60.0)
        assert dl is not None and "daily_loss" in dl

        # Clear daily loss and verify 20% drawdown below $550 peak (< $440) trips drawdown halt
        g2.resume(why="next_day")
        dd = g2.evaluate_equity(shard0_cash_usd=435.0, shard2_cash_usd=0.0, positions_marked_usd=0.0, now_ts=day2 + 120.0)
        assert dd is not None and "drawdown" in dd
    finally:
        g2.close()

    st = sbe_live_status(db)
    assert st["available"] is True
    assert st["halted_reason"] is not None and "drawdown" in st["halted_reason"]


def test_sbe_live_runner_per_shard_order_groups_and_halt_wipe(tmp_path):
    pem = _pem()
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path.endswith("/order_groups/create"):
            idx = (body or {}).get("exchange_index", 0)
            return httpx.Response(201, json={"order_group_id": f"og-shard-{idx}"})
        if request.url.path.endswith("/series/fee_changes"):
            return httpx.Response(200, json={"series_fee_change_arr": []})
        if "/series/" in request.url.path:
            t = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"series": {"ticker": t, "fee_type": "quadratic", "fee_multiplier": 1}})
        return httpx.Response(204)

    class StubDemoClient(KalshiClient):
        def balance(self):
            return {
                "balance_breakdown": [
                    {"exchange_index": 0, "balance": "350.0000"},
                    {"exchange_index": 2, "balance": "150.0000"},
                ]
            }

    async def scenario() -> None:
        sc = StubDemoClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(
            env="demo",
            db_path=str(tmp_path / "live_drill.sqlite"),
            bankroll_usd=500.0,
            watched_zero_fee_series=("KXBTCD", "KXHIGHNY"),
        )
        runner = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            pre = await runner.run_preflight()
            assert pre["fee_guard_ok"] is True
            assert pre["shard_balances"] == {0: 350.0, 2: 150.0}
            assert pre["engines_enabled"]["rfq"] is False

            groups = await runner.init_shard_order_groups()
            assert groups == {0: "og-shard-0", 2: "og-shard-2"}

            # Trigger 20% drawdown (< $400) -> must immediately delete BOTH shard order groups!
            reason = await runner.check_risk_and_halt_if_needed(
                shard0_cash_usd=250.0,
                shard2_cash_usd=100.0,
                positions_marked_usd=25.0,
                now_ts=1_700_000_000.0,
            )
            assert reason is not None and "drawdown" in reason
            assert runner.shard_order_groups == {}
            del_paths = [p for m, p, _ in calls if m == "DELETE"]
            assert any(p.endswith("/og-shard-0") for p in del_paths)
            assert any(p.endswith("/og-shard-2") for p in del_paths)
        finally:
            await runner.aclose()

    asyncio.run(scenario())


def test_sbe_live_execution_runner_blocks_orders_when_halted_and_calibrates_weather(tmp_path):
    from pmbot.engines.weather_anchor import calibrate_station_ensemble, fit_station_calibration

    # Weather station bias (+2.0F warm model bias) + underdispersed spread calibration
    obs = [
        (50.0, [51.5, 52.0, 52.5]),
        (55.0, [54.5, 55.0, 55.5]),
        (48.0, [51.5, 52.0, 52.5]),
        (52.0, [54.5, 55.0, 55.5]),
    ]
    cal = fit_station_calibration("KNYC", obs)
    assert cal.samples == 4
    assert cal.bias_f == pytest.approx(2.25, abs=0.01)
    assert cal.spread_scale > 1.5
    calibrated = calibrate_station_ensemble([51.5, 52.0, 52.5], bias_f=cal.bias_f, spread_scale=cal.spread_scale)
    assert sum(calibrated) / len(calibrated) == pytest.approx(52.0 - cal.bias_f, abs=0.01)
    assert (max(calibrated) - min(calibrated)) > (52.5 - 51.5)

    # Halted SBELiveRunner refuses opening orders on its inner execution runner
    pem = _pem()
    placed: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            placed.append(json.loads(request.content.decode()))
            return httpx.Response(201, json={"order": {"order_id": "ex-1", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    async def run() -> None:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "halt_block.sqlite"), bankroll_usd=500.0)
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.risk.halt("test_drawdown_halt")
            inner = live.build_execution_runner()
            assert inner.cfg.client_prefix == "sbel-"
            # Opening order is refused while halted
            res_open = await inner._place_live_order(engine="lip", ticker="MKT-X", side="no", price=0.60, contracts=5, closing=False)
            assert res_open is None
            assert placed == []
            # Closing unwind order is still permitted
            res_close = await inner._place_live_order(engine="cls", ticker="MKT-X", side="yes", price=0.40, contracts=5, closing=True)
            assert res_close is not None and res_close.client_order_id.startswith("sbel-cls-")
            assert len(placed) == 1
        finally:
            await live.aclose()

    asyncio.run(run())
