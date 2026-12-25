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
            enable_crypto=True,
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
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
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


def test_reconcile_uses_exchange_portfolio_value_mtm_across_restart_and_crash(tmp_path):
    """LiveRiskGuard must use Kalshi's exchange-marked portfolio_value_dollars (not cost basis).

    1. On a clean restart with $200 cash + $300 open positions (local open_inventory_cost == $0),
       equity must evaluate to $500 so it does NOT fire a spurious drawdown halt.
    2. On an intraday unrealized crash ($300 cash + $50 MTM while cost basis is still $200),
       equity must evaluate to $350 (< $400 20% drawdown floor), immediately halting and deleting
       all owned shard order groups.
    """
    pem = _pem()
    deleted_groups: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE" and "/order_groups/" in request.url.path:
            deleted_groups.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(204)
        return httpx.Response(200, json={"orders": []})

    bal_state = {"cash0": "200.0000", "cash2": "0.0000", "pv": "300.0000"}

    class StubClient(KalshiClient):
        def balance(self):
            return {
                "balance_breakdown": [
                    {"exchange_index": 0, "balance": bal_state["cash0"]},
                    {"exchange_index": 2, "balance": bal_state["cash2"]},
                ],
                "portfolio_value_dollars": bal_state["pv"],
            }

        def orders(self, **kwargs):
            return []

        def fills(self, **kwargs):
            return []

        def positions(self):
            return []

    async def scenario() -> None:
        sc = StubClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(
            env="demo",
            db_path=str(tmp_path / "mtm_risk.sqlite"),
            bankroll_usd=500.0,
            max_drawdown=0.20,
            weather_max_market_disagreement=0.22,
        )
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
            inner = live.build_execution_runner()
            assert inner.cfg.weather_max_market_disagreement == pytest.approx(0.22)
            assert inner._total_open_inventory_cost() == 0.0

            # Step 1: Restart with $200 cash + $300 exchange portfolio value -> $500 equity, NO halt
            await inner._reconcile_once()
            assert live.risk.halted_reason is None
            assert inner._exchange_portfolio_value_usd == pytest.approx(300.0)
            assert inner.heartbeat_dict()["exchange_portfolio_value_usd"] == pytest.approx(300.0)

            # Step 2: Intraday crash: $300 cash + $50 MTM (even while local cost basis claims $200!)
            inner.open_inventory_cost["MKT-CRASH"] = 200.0
            bal_state["cash0"] = "300.0000"
            bal_state["pv"] = "50.0000"
            await inner._reconcile_once()
            assert live.risk.halted_reason is not None and "drawdown" in live.risk.halted_reason
            assert set(deleted_groups) == {"og-s0", "og-s2"}
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_live_config_250_scaling_and_prod_lip_program_selection(tmp_path):
    """Verify $250 proportional caps and real active LIP program selection on PROD."""
    import time

    cfg_250 = LiveSBEConfig(env="demo", db_path=str(tmp_path / "s250.sqlite"), bankroll_usd=250.0)
    assert cfg_250.max_quote_usd == pytest.approx(15.0)
    assert cfg_250.min_free_cash_usd == pytest.approx(50.0)

    cfg_500 = LiveSBEConfig(env="demo", db_path=str(tmp_path / "s500.sqlite"), bankroll_usd=500.0)
    assert cfg_500.max_quote_usd == pytest.approx(25.0)
    assert cfg_500.min_free_cash_usd == pytest.approx(100.0)

    now = time.time()
    import datetime as dt

    start_iso = dt.datetime.fromtimestamp(now - 2 * 86400, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = dt.datetime.fromtimestamp(now + 10 * 86400, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    close_iso = dt.datetime.fromtimestamp(now + 20 * 86400, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pem = _pem()

    class StubProdClient(KalshiClient):
        def get(self, path: str, **params):
            if path == "/incentive_programs":
                return {
                    "incentive_programs": [
                        {
                            "id": "p-good",
                            "market_ticker": "KXGOOD-26DEC-A",
                            "series_ticker": "KXGOOD",
                            "incentive_type": "liquidity",
                            "period_reward": 5000000,  # $500 -> ~$26/day reward pool
                            "target_size_fp": "100",
                            "discount_factor_bps": 9000,
                            "start_date": start_iso,
                            "end_date": end_iso,
                        },
                        {
                            "id": "p-sports",
                            "market_ticker": "KXSPORT-26DEC-A",
                            "series_ticker": "KXSPORT",
                            "incentive_type": "liquidity",
                            "period_reward": 500000,
                            "target_size_fp": "100",
                            "discount_factor_bps": 9000,
                            "start_date": start_iso,
                            "end_date": end_iso,
                        },
                    ]
                }
            if path == "/markets":
                return {
                    "markets": [
                        {
                            "ticker": "KXGOOD-26DEC-A",
                            "event_ticker": "KXGOOD-26DEC",
                            "status": "active",
                            "exchange_index": 0,
                            "yes_bid_dollars": "0.20",
                            "yes_ask_dollars": "0.24",
                            "yes_bid_size_fp": "50",
                            "yes_ask_size_fp": "50",
                            "last_price_dollars": "0.22",
                            "previous_price_dollars": "0.22",
                            "volume_fp": "200",
                            "volume_24h_fp": "50",
                            "open_interest_fp": "100",
                            "open_time": start_iso,
                            "close_time": close_iso,
                            "expected_expiration_time": close_iso,
                        },
                        {
                            "ticker": "KXSPORT-26DEC-A",
                            "event_ticker": "KXSPORT-26DEC",
                            "status": "active",
                            "exchange_index": 0,
                            "yes_bid_dollars": "0.40",
                            "yes_ask_dollars": "0.44",
                            "yes_bid_size_fp": "50",
                            "yes_ask_size_fp": "50",
                            "last_price_dollars": "0.42",
                            "previous_price_dollars": "0.42",
                            "volume_fp": "200",
                            "volume_24h_fp": "50",
                            "open_interest_fp": "100",
                            "open_time": start_iso,
                            "close_time": close_iso,
                            "expected_expiration_time": close_iso,
                        },
                    ]
                }
            return {}

        def request(self, method: str, path: str, **kwargs):
            if path == "/markets/orderbooks":
                return {
                    "orderbooks": [
                        {
                            "ticker": "KXGOOD-26DEC-A",
                            "orderbook_fp": {
                                "yes_dollars": [["0.20", "150.0"]],
                                "no_dollars": [["0.76", "150.0"]],
                            },
                        },
                        {
                            "ticker": "KXSPORT-26DEC-A",
                            "orderbook_fp": {
                                "yes_dollars": [["0.40", "150.0"]],
                                "no_dollars": [["0.56", "150.0"]],
                            },
                        },
                    ]
                }
            return {}

        def series_list(self):
            return [
                {"ticker": "KXGOOD", "category": "Economics", "fee_type": "quadratic", "fee_multiplier": 1.0},
                {"ticker": "KXSPORT", "category": "Sports", "fee_type": "quadratic", "fee_multiplier": 1.0},
            ]

    async def scenario() -> None:
        sc = StubProdClient(PROD, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(PROD, key_id="k", private_key_pem=pem)
        cfg = LiveSBEConfig(
            env="prod",
            confirm_live=True,
            db_path=str(tmp_path / "prod_lip.sqlite"),
            bankroll_usd=250.0,
        )
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            inner = live.build_execution_runner()
            assert inner._allow_prod is True
            programs, cands = inner._select_prod_lip_candidates_sync()
            assert "KXGOOD-26DEC-A" in programs
            # Sports excluded; cheap YES (< 0.35) rejected by Bartlett-O'Hara optimism tax; NO passes!
            assert len(cands) == 1
            ticker, side, price, qty, score, queue_ahead = cands[0]
            assert ticker == "KXGOOD-26DEC-A"
            assert side == "no"
            assert price == pytest.approx(0.76)
            assert qty * price <= 15.0 + 1e-6
            assert queue_ahead >= 0.0

            # Pre-entry quietness blocks ticker if traded within min_entry_quiet_s
            inner._last_trade_ts["KXGOOD-26DEC-A"] = now - 30.0
            _, cands_busy = inner._select_prod_lip_candidates_sync()
            assert cands_busy == []
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_sbe_live_persists_lp_accruals_across_restarts_and_collect_sbe_live(tmp_path):
    """Verify OrderbookSnapshot accrual tracking, SQLite persistence across restarts, and dashboard telemetry."""
    from pmbot import lp
    from pmbot.kalshi import sbe
    from pmbot.web.collectors import collect_sbe_live

    import time

    pem = _pem()
    db_file = tmp_path / "live_accrual.sqlite"
    t0 = time.time()
    prog = lp.Program(
        ticker="KXSUEZ-TEST",
        series_ticker="KXSUEZ",
        reward_day=100.0,
        target=100.0,
        discount=0.9,
        start_ts=t0 - 3600.0,
        end_ts=t0 + 5 * 86400.0,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            return httpx.Response(201, json={"order": {"order_id": "ex-acc-1", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    async def phase1() -> float:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(db_file), bankroll_usd=250.0)
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
            inner = live.build_execution_runner()
            inner._shard_balances = {0: 250.0}
            inner.shield.set_program(prog)
            # Place live LIP quote and deliver an SBE OrderbookSnapshot
            lo = await inner._place_live_order(
                engine="lip",
                ticker="KXSUEZ-TEST",
                side="no",
                price=0.20,
                contracts=50.0,
                closing=False,
                exchange_index=0,
            )
            assert lo is not None
            snap = sbe.OrderbookSnapshot(
                sid=1,
                seq=1,
                sending_ts_ms=int(t0 * 1000),
                request_id=0,
                market_ticker="KXSUEZ-TEST",
                market_id="m1",
                yes_levels=[(0.78, 150.0)],
                no_levels=[(0.20, 150.0)],
                clock=1,
            )
            inner.books.apply_snapshot(snap)
            inner.handle_main_event(snap)
            # Advance 1 hour and flush accruals -> should record positive estimated LIP reward!
            total, payable = inner.flush_accruals(now_ts=lo.placed_ts + 3600.0)
            assert total > 0.5
            assert inner.heartbeat_dict()["lp_accrued_est_usd"] == pytest.approx(total)
            return total
        finally:
            await live.aclose()

    accrued_1 = asyncio.run(phase1())

    # Restart with fresh runner on same DB -> base accrual must be loaded without double counting!
    sc2 = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
    ex2 = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
    live2 = SBELiveRunner(LiveSBEConfig(env="demo", db_path=str(db_file), bankroll_usd=250.0), sync_client=sc2, executor=ex2)
    try:
        inner2 = live2.build_execution_runner()
        assert inner2._last_accrued_by_ticker["KXSUEZ-TEST"] == pytest.approx(accrued_1, rel=1e-4)
        total2, _ = inner2.flush_accruals()
        assert total2 == pytest.approx(accrued_1, rel=1e-4)
    finally:
        asyncio.run(live2.aclose())

    # Verify collect_sbe_live surfaces estimated_rewards & accrued_markets cleanly
    snap_dict = collect_sbe_live(tmp_path, live_db=db_file)
    assert snap_dict["available"] is True
    assert snap_dict["estimated_rewards"] == pytest.approx(accrued_1, rel=1e-3)
    assert snap_dict["accrued_markets"][0]["ticker"] == "KXSUEZ-TEST"


def test_reconcile_ignores_inflight_cancel_race_and_deduplicates_risk_halt(tmp_path):
    """Reproduces the 2026-12-13 06:31-06:32 EST in-flight batch_cancel race:

    1. An order cancelled locally while `_reconcile_sync` is in-flight must NOT be
       counted as an orphan (`drift == 0`), preventing spurious 2x drift halts.
    2. A genuine unknown orphan present across 2 consecutive reconciles MUST still
       trip the durable halt, and subsequent reconciles must NOT spam duplicate
       `risk_halt` events.
    """
    import time
    from pmbot.sbe_demo import _LiveOrder

    pem = _pem()
    cancelled_ex_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE" and "/orders/" in request.url.path:
            cancelled_ex_ids.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={})
        if request.method == "DELETE" and "/order_groups/" in request.url.path:
            return httpx.Response(204)
        return httpx.Response(200, json={"orders": []})

    ex_orders_state: list[dict] = []

    class RaceClient(KalshiClient):
        def balance(self):
            return {
                "balance_breakdown": [{"exchange_index": 0, "balance": "250.0000"}],
                "portfolio_value_dollars": "0.0000",
            }

        def orders(self, **kwargs):
            return list(ex_orders_state)

        def fills(self, **kwargs):
            return []

        def positions(self):
            return []

    async def scenario() -> None:
        sc = RaceClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(
            env="demo",
            db_path=str(tmp_path / "race.sqlite"),
            bankroll_usd=250.0,
            max_consecutive_drift=2,
            enable_rfq=False,
        )
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            inner = live.build_execution_runner()
            assert inner.cfg.enable_rfq is False

            # Case 1: Order cancelled by our own _cancel_worker_loop 0.4s before reconcile finishes
            now_ts = time.time()
            coid_race = "sbel-lip-race1234"
            inner._recently_closed_cids[coid_race] = now_ts - 0.4
            ex_orders_state[:] = [{"client_order_id": coid_race, "order_id": "ex-race-1", "status": "resting"}]

            await inner._reconcile_once()
            assert inner.last_drift == 0
            assert live.risk.halted_reason is None
            assert cancelled_ex_ids == []

            # Case 2: Genuine unknown orphan (never in live_orders or recently_closed) across 2 checks
            ex_orders_state[:] = [{"client_order_id": "sbel-lip-trueorphan", "order_id": "ex-orph-1", "status": "resting"}]
            await inner._reconcile_once()
            assert inner.last_drift == 1
            assert live.risk.halted_reason is None

            await inner._reconcile_once()
            assert inner.last_drift == 1
            assert live.risk.halted_reason is not None and "reconcile_drift" in live.risk.halted_reason

            # Case 3: Subsequent reconciles while already halted must NOT spam duplicate risk_halt rows
            ex_orders_state[:] = []
            await inner._reconcile_once()
            await inner._reconcile_once()
            halt_rows = inner.store.con.execute(
                "SELECT COUNT(*) FROM sbe_demo_events WHERE kind = 'risk_halt'"
            ).fetchone()[0]
            assert halt_rows == 1
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_post_sweep_closing_offer_avoids_air_pocket_and_reprices(tmp_path):
    """Regression for KXRT-ART-90 post-sweep fire-sale: never fire immediate cls into an air pocket.

    1. `compute_safe_closing_offer` refuses blown-out spreads (>12c) and caps closing offers
       to at most +1 tick above the resting opposing best bid (never jumping into empty spread).
    2. `FillEvent` records `_last_opening_fill_ts` and does NOT immediately fire a `cls` order.
    3. `_unwind_open_inventory` waits out `unwind_cooldown_s`, skips blown-out books, places a
       passive closing offer once refilled, and cancels (`close_reprice`) if the market reverts.
    """
    import time
    from pmbot.kalshi import sbe
    from pmbot.sbe_demo import compute_safe_closing_offer

    # Exact post-sweep air pocket (0.41 / 0.67 = 26c spread): must refuse
    assert compute_safe_closing_offer(0.41, 0.67, "no", 25.0) is None
    # Moderate 9c spread (0.41 / 0.50): must cap at opp_best_bid + 0.01 = 0.42 (not 0.47!)
    assert compute_safe_closing_offer(0.41, 0.50, "no", 25.0) == ("yes", 0.42)
    # Refilled tight book (0.44 / 0.46): passive top-of-book YES @ 0.45 (NO @ 0.55)
    assert compute_safe_closing_offer(0.44, 0.46, "no", 25.0) == ("yes", 0.45)
    # Held YES side symmetry: yb=0.54, ya=0.56 => opp_best_bid (NO) = 0.44 => NO @ 0.45
    assert compute_safe_closing_offer(0.54, 0.56, "yes", 25.0) == ("no", 0.45)

    pem = _pem()
    placed: list[dict] = []
    book_state = {"yb": "0.4100", "ya": "0.6700"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            body = json.loads(request.content.decode())
            placed.append(body)
            return httpx.Response(201, json={"order": {"order_id": f"ex-cls-{len(placed)}", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    class BookStubClient(KalshiClient):
        def get(self, path, **params):
            return {
                "markets": [
                    {
                        "ticker": "KXRT-ART-90",
                        "status": "active",
                        "yes_bid_dollars": book_state["yb"],
                        "yes_ask_dollars": book_state["ya"],
                    }
                ]
            }

    async def scenario() -> None:
        sc = BookStubClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "cls_safe.sqlite"), bankroll_usd=250.0)
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
            inner = live.build_execution_runner()
            inner._shard_balances = {0: 250.0}
            lo = await inner._place_live_order(
                engine="lip", ticker="KXRT-ART-90", side="no", price=0.58, contracts=25.0, closing=False
            )
            assert lo is not None
            placed.clear()

            # Step 1: Fill arrives via SBE during sweep -> MUST NOT place an immediate cls order
            fill_ev = sbe.FillEvent(
                sid=1,
                seq=1,
                sending_ts_ms=0,
                request_id=None,
                exchange_index=0,
                event_ts_ms=int(time.time() * 1000),
                yes_price=0.42,
                count=25.0,
                fee_cost=0.0,
                post_position=-25.0,
                is_taker=False,
                side="ask",
                purchased_side="no",
                action="buy",
                subaccount=2,
                trade_id="tr-sweep-1",
                order_id=lo.exchange_order_id,
                market_ticker="KXRT-ART-90",
                client_order_id=lo.client_order_id,
            )
            inner.handle_main_event(fill_ev)
            await asyncio.sleep(0.02)
            assert placed == []
            assert "KXRT-ART-90" in inner._last_opening_fill_ts

            # Step 2: Inside 60s cooldown -> _unwind_open_inventory skips
            await inner._unwind_open_inventory({"KXRT-ART-90": -25.0})
            assert placed == []

            # Step 3: Cooldown elapsed, but book is still blown out (0.41 / 0.67) -> skips
            inner._last_opening_fill_ts["KXRT-ART-90"] = time.time() - 120.0
            await inner._unwind_open_inventory({"KXRT-ART-90": -25.0})
            assert placed == []

            # Step 4: Book refills to 0.44 / 0.46 -> places passive YES @ 0.45 (NO @ 0.55)
            book_state["yb"], book_state["ya"] = "0.4400", "0.4600"
            await inner._unwind_open_inventory({"KXRT-ART-90": -25.0})
            assert len(placed) == 1
            assert placed[0]["side"] == "bid"
            assert float(placed[0]["price"]) == pytest.approx(0.45)

            # Step 5: Market reverts further in our favor (YES falls to 0.40 / 0.42) -> cancel stale cls
            book_state["yb"], book_state["ya"] = "0.4000", "0.4200"
            await inner._unwind_open_inventory({"KXRT-ART-90": -25.0})
            queued_coid, queued_reason = inner._cancel_queue.get_nowait()
            assert queued_reason == "close_reprice"
            assert queued_coid in inner.live_orders
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_weather_cancels_stale_behind_book_orders(tmp_path):
    """Resting Engine 4 weather bids that fall behind a 0.99 dead book must cancel to free LIP capital."""
    import datetime as dt
    from pmbot.engines import weather_anchor

    pem = _pem()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            return httpx.Response(201, json={"order": {"order_id": "ex-wth-1", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    async def scenario() -> None:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "wth_stale.sqlite"), bankroll_usd=250.0)
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
            inner = live.build_execution_runner()
            inner._shard_balances = {0: 250.0}
            lo = await inner._place_live_order(
                engine="wth", ticker="KXHIGHNY-26DEC13-T53", side="no", price=0.98, contracts=15.0
            )
            assert lo is not None
            # Market is now dead at YES 0.00 / 0.01 (NO best bid = 0.99 > our 0.98 bid)
            rep = weather_anchor.WeatherEventReport(
                event_ticker="KXHIGHNY-26DEC13",
                series_ticker="KXHIGHNY",
                icao="KNYC",
                target_date=dt.date(2026, 12, 13),
                observed_max_f=56.0,
                observed_min_f=42.0,
                forecast_rem_max_f=50.0,
                forecast_rem_min_f=44.0,
                remaining_hours=2.0,
                sigma_f=1.0,
                signals=[
                    weather_anchor.WeatherSignal(
                        ticker="KXHIGHNY-26DEC13-T53",
                        event_ticker="KXHIGHNY-26DEC13",
                        series_ticker="KXHIGHNY",
                        icao="KNYC",
                        strike_type="greater",
                        floor_strike=53.0,
                        cap_strike=None,
                        fair_prob=0.0,
                        market_bid=0.0,
                        market_ask=0.01,
                        edge_vs_mid=-0.005,
                        hard_bound_state="dead",
                        is_stale_quote=False,
                        favorite_side="no",
                        favorite_maker_bid=0.98,
                        favorite_ev_per_contract=0.02,
                        lip_reward_day=0.0,
                    )
                ],
            )
            n = inner._cancel_stale_weather_orders([rep])
            assert n == 1
            coid, reason = inner._cancel_queue.get_nowait()
            assert coid == lo.client_order_id
            assert reason == "wth_behind_book"
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_lease_renewal_sends_total_contracts_after_partial_fill(tmp_path):
    """Regression: Kalshi V2 /amend expects total order quantity (lo.contracts), not lo.remaining."""
    import time
    from pmbot.kalshi import sbe

    pem = _pem()
    amend_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            return httpx.Response(201, json={"order": {"order_id": "ex-part-1", "status": "resting"}})
        if request.method == "POST" and request.url.path.endswith("/amend"):
            amend_payloads.append(json.loads(request.content.decode()))
            return httpx.Response(200, json={"order": {"order_id": "ex-part-1", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    async def scenario() -> None:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "partial_amend.sqlite"), bankroll_usd=250.0)
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
            inner = live.build_execution_runner()
            lo = await inner._place_live_order(
                engine="cls", ticker="KXTRUMPVH-26DEC18-T36.9", side="no", price=0.60, contracts=38.0, closing=True
            )
            assert lo is not None
            # Partial fill of 28/38 contracts leaves remaining == 10.0
            inner.handle_main_event(
                sbe.FillEvent(
                    sid=1,
                    seq=1,
                    sending_ts_ms=0,
                    request_id=None,
                    exchange_index=0,
                    event_ts_ms=int(time.time() * 1000),
                    yes_price=0.40,
                    count=28.0,
                    fee_cost=0.0,
                    post_position=10.0,
                    is_taker=False,
                    side="ask",
                    purchased_side="no",
                    action="buy",
                    subaccount=2,
                    trade_id="tr-part-1",
                    order_id="ex-part-1",
                    market_ticker="KXTRUMPVH-26DEC18-T36.9",
                    client_order_id=lo.client_order_id,
                )
            )
            assert lo.remaining == pytest.approx(10.0)
            assert lo.contracts == pytest.approx(38.0)

            # Force expiry inside lease_renew_before_s and trigger renewal
            now_ts = time.time()
            lo.expires_ts = now_ts + 60.0
            n = await inner._renew_due_leases_once(now_ts=now_ts)
            assert n == 1
            assert len(amend_payloads) == 1
            # Must send total quantity 38.00 (NOT remaining 10.00!) to avoid 400 invalid_amend_quantity_for_order
            assert amend_payloads[0]["count"] == "38.00"
            assert amend_payloads[0]["side"] == "ask"
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_live_lp_no_only_and_uncapped_closing_offers_past_six(tmp_path):
    """Regression: LiveSBEConfig enforces strict NO-only opening LIP quotes while still
    placing YES closing offers on held NO positions and covering >6 simultaneous positions."""
    from dataclasses import dataclass

    @dataclass
    class _FakeSideQuote:
        ticker: str
        side: str
        price: float
        contracts: float
        closing: bool = False
        queue_ahead: float = 10.0
        _net_y: float = 0.25

        def net_yield_day(self, _cfg) -> float:
            return self._net_y

    pem = _pem()
    placed: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            body = json.loads(request.content.decode())
            placed.append(body)
            return httpx.Response(201, json={"order": {"order_id": f"ex-cls-{len(placed)}", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    class StubClient(KalshiClient):
        def get(self, path: str, **params):
            if path == "/markets":
                tickers = str(params.get("tickers", "")).split(",")
                return {
                    "markets": [
                        {"ticker": t, "yes_bid_dollars": "0.5000", "yes_ask_dollars": "0.5400"}
                        for t in tickers
                        if t
                    ]
                }
            return {}

    async def scenario() -> None:
        sc = StubClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "no_only_cls.sqlite"), bankroll_usd=250.0)
        assert cfg.lp_no_only is True
        assert cfg.max_closing_offers == 24
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
            inner = live.build_execution_runner()
            assert inner.cfg.lp_no_only is True
            assert inner.cfg.max_closing_offers == 24

            # 1. Opening LIP filter must reject high-yield YES candidates and keep NO candidates
            ranked = [
                _FakeSideQuote(ticker="KXTRUMPACT-T3", side="yes", price=0.65, contracts=20, _net_y=0.50),
                _FakeSideQuote(ticker="KXSUEZ-T320", side="no", price=0.56, contracts=20, _net_y=0.10),
            ]
            filtered = inner._filter_prod_lip_ranked(ranked, now_ts=1_800_000_000.0)
            assert [c[0] for c in filtered] == ["KXSUEZ-T320"]
            assert filtered[0][1] == "no"

            # 2. Seven simultaneous open positions (6 NO + 1 YES) must ALL receive closing offers
            ex_pos: dict[str, float] = {}
            for i in range(6):
                t = f"MKT-NO-{i}"
                inner.net_positions[t] = -10.0
                ex_pos[t] = -10.0
            inner.net_positions["MKT-YES-7"] = 10.0
            ex_pos["MKT-YES-7"] = 10.0

            await inner._unwind_open_inventory(ex_pos)
            assert len(placed) == 7
            # Held NO positions must still close via YES bids (Kalshi V2 side == "bid")
            yes_closes = [p for p in placed if p["ticker"].startswith("MKT-NO-") and p["side"] == "bid"]
            no_closes = [p for p in placed if p["ticker"] == "MKT-YES-7" and p["side"] == "ask"]
            assert len(yes_closes) == 6
            assert len(no_closes) == 1
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_post_fill_portfolio_value_lag_confirms_next_tick_and_still_halts_real_loss(tmp_path):
    """Regression: Kalshi /portfolio/balance updates cash immediately on a fill while
    portfolio_value_dollars can lag by ~10-60s. Within 90s of a fill, require a second
    consecutive reconcile breach before firing a durable halt (pausing opening quotes
    during the 60s confirmation tick), while halting immediately if the loss persists."""
    import time

    pem = _pem()
    deleted_groups: list[str] = []
    placed: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            placed.append(json.loads(request.content.decode()))
            return httpx.Response(201, json={"order": {"order_id": f"ex-{len(placed)}", "status": "resting"}})
        if request.method == "DELETE" and "/order_groups/" in request.url.path:
            deleted_groups.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(204)
        return httpx.Response(200, json={"orders": []})

    bal_state = {"cash0": "198.5700", "pv": "36.3451"}  # day_start = 234.9151, 8% floor = 216.1219

    class StubClient(KalshiClient):
        def balance(self):
            return {
                "balance_breakdown": [
                    {"exchange_index": 0, "balance": bal_state["cash0"]},
                    {"exchange_index": 2, "balance": "0.0000"},
                ],
                "portfolio_value_dollars": bal_state["pv"],
            }

        def orders(self, **kwargs):
            return []

        def fills(self, **kwargs):
            return []

        def positions(self):
            return []

    async def scenario() -> None:
        sc = StubClient(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(
            env="demo",
            db_path=str(tmp_path / "pv_lag.sqlite"),
            bankroll_usd=250.0,
            max_drawdown=0.20,
            daily_loss_limit=0.08,
        )
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0"}
            inner = live.build_execution_runner()
            # Baseline reconcile establishes day_start = 234.9151
            await inner._reconcile_once()
            assert live.risk.halted_reason is None
            assert live.risk.consecutive_equity_breaches == 0

            # Simulate a $14.62 fill 7s ago where cash drops immediately but pv lags at stale $36.3451
            inner._last_any_fill_ts = time.time() - 7.0
            bal_state["cash0"] = "177.6295"
            bal_state["pv"] = "36.3437"  # sum = 213.9732 < 216.1219
            await inner._reconcile_once()
            assert live.risk.halted_reason is None
            assert live.risk.consecutive_equity_breaches == 1
            assert deleted_groups == []
            # Opening orders must be paused during confirmation tick; closing orders still allowed
            assert await inner._place_live_order(engine="lip", ticker="MKT-A", side="no", price=0.50, contracts=5, closing=False) is None
            assert await inner._place_live_order(engine="cls", ticker="MKT-A", side="yes", price=0.50, contracts=5, closing=True) is not None

            # Next tick: Kalshi portfolio_value_dollars catches up (+14.62 -> 50.9637, eq = 228.5932)
            bal_state["pv"] = "50.9637"
            await inner._reconcile_once()
            assert live.risk.halted_reason is None
            assert live.risk.consecutive_equity_breaches == 0
            assert await inner._place_live_order(engine="lip", ticker="MKT-B", side="no", price=0.50, contracts=5, closing=False) is not None

            # Now simulate a genuine persistent loss across 2 consecutive ticks even with recent fills
            inner._last_any_fill_ts = time.time() - 5.0
            bal_state["cash0"] = "170.0000"
            bal_state["pv"] = "40.0000"  # eq = 210.00 < 216.12
            await inner._reconcile_once()
            assert live.risk.halted_reason is None
            assert live.risk.consecutive_equity_breaches == 1
            # Tick 2 still breached -> MUST halt immediately and delete order group
            inner._last_any_fill_ts = time.time() - 5.0
            await inner._reconcile_once()
            assert live.risk.halted_reason is not None and "daily_loss" in live.risk.halted_reason
            assert deleted_groups == ["og-s0"]
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_compute_program_accruals_isolates_current_period_and_skips_weather_anomaly(tmp_path):
    import datetime as dt
    from pmbot import lp
    from pmbot.engines import weather_anchor
    from pmbot.sbe_demo import compute_program_accruals, select_weather_execution_candidates

    day1_start = 1_797_224_400.0
    day2_start = day1_start + 86_400.0
    day2_end = day2_start + 86_400.0
    programs = {
        "KXTRUMPACT-26DEC13-T5": lp.Program("KXTRUMPACT-26DEC13-T5", "KXTRUMPACT", 100.0, 250.0, 0.9, day2_start, day2_end),
        "KXGOVTFULLFUND-27MAR-27MAR21": lp.Program("KXGOVTFULLFUND-27MAR-27MAR21", "KXGOVTFULLFUND", 27.0, 250.0, 0.9, day1_start, day2_end + 3 * 86_400.0),
    }
    entries = [
        (day1_start + 3600.0, "KXTRUMPACT-26DEC13-T5", 2.4586),
        (day2_start + 1800.0, "KXTRUMPACT-26DEC13-T5", 0.0209),
        (day1_start + 7200.0, "KXGOVTFULLFUND-27MAR-27MAR21", 0.3786),
        (day2_start + 3600.0, "KXGOVTFULLFUND-27MAR-27MAR21", 0.4100),
    ]
    per_prog = compute_program_accruals(entries, programs)
    assert per_prog["KXTRUMPACT-26DEC13-T5"] == pytest.approx(0.0209, abs=1e-6)
    assert per_prog["KXGOVTFULLFUND-27MAR-27MAR21"] == pytest.approx(0.7886, abs=1e-6)

    sig = weather_anchor.WeatherSignal(
        ticker="KXHIGHMIA-26DEC15-B79.5",
        event_ticker="KXHIGHMIA-26DEC15",
        series_ticker="KXHIGHMIA",
        icao="KMIA",
        strike_type="between",
        floor_strike=79.0,
        cap_strike=80.0,
        fair_prob=0.0,
        market_bid=0.10,
        market_ask=0.12,
        edge_vs_mid=-0.11,
        hard_bound_state="dead",
        is_stale_quote=True,
        favorite_side="no",
        favorite_maker_bid=0.90,
        favorite_ev_per_contract=0.10,
        lip_reward_day=0.0,
    )
    rep_bad = weather_anchor.WeatherEventReport(
        event_ticker="KXHIGHMIA-26DEC15",
        series_ticker="KXHIGHMIA",
        icao="KMIA",
        target_date=dt.date(2026, 12, 15),
        observed_max_f=78.98,
        observed_min_f=68.0,
        forecast_rem_max_f=70.0,
        forecast_rem_min_f=68.0,
        remaining_hours=2.0,
        sigma_f=0.5,
        signals=[sig],
        has_sensor_anomaly=True,
    )
    assert select_weather_execution_candidates([rep_bad]) == []


def test_rest_fill_sync_keeps_partial_fill_resting_in_sqlite(tmp_path):
    import time

    pem = _pem()
    ex_orders_state: list[dict] = []
    rest_fills_state: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            return httpx.Response(201, json={"order": {"order_id": "ex-part-sync", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    class PartialFillClient(KalshiClient):
        def balance(self):
            return {
                "balance_breakdown": [{"exchange_index": 0, "balance": "200.0000"}],
                "portfolio_value_dollars": "50.0000",
            }

        def orders(self, **kwargs):
            return list(ex_orders_state)

        def fills(self, **kwargs):
            return list(rest_fills_state)

        def positions(self):
            return []

    async def scenario() -> None:
        sc = PartialFillClient(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "part_sync.sqlite"), bankroll_usd=250.0)
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        try:
            live.shard_order_groups = {0: "og-s0", 2: "og-s2"}
            inner = live.build_execution_runner()
            lo = await inner._place_live_order(
                engine="cls", ticker="KXHORMUZ-TEST", side="yes", price=0.87, contracts=48.0, closing=True
            )
            assert lo is not None
            ex_orders_state[:] = [{"client_order_id": lo.client_order_id, "order_id": "ex-part-sync", "status": "resting"}]
            rest_fills_state[:] = [
                {
                    "fill_id": "fill-part-1",
                    "order_id": "ex-part-sync",
                    "ticker": "KXHORMUZ-TEST",
                    "side": "yes",
                    "yes_price_dollars": "0.8700",
                    "count_fp": "0.60",
                    "fee_cost": "0.0000",
                    "ts": time.time(),
                }
            ]
            await inner._reconcile_once()
            row = inner.store.con.execute(
                "SELECT status, cancel_reason FROM sbe_demo_orders WHERE client_order_id = ?",
                [lo.client_order_id],
            ).fetchone()
            assert row["status"] == "resting"
            assert lo.client_order_id in inner.live_orders
            assert inner.live_orders[lo.client_order_id].remaining == pytest.approx(47.4, abs=1e-6)

            ex_orders_state[:] = []
            rest_fills_state.append(
                {
                    "fill_id": "fill-part-2",
                    "order_id": "ex-part-sync",
                    "ticker": "KXHORMUZ-TEST",
                    "side": "yes",
                    "yes_price_dollars": "0.8700",
                    "count_fp": "47.40",
                    "fee_cost": "0.0000",
                    "ts": time.time(),
                }
            )
            await inner._reconcile_once()
            row2 = inner.store.con.execute(
                "SELECT status, cancel_reason FROM sbe_demo_orders WHERE client_order_id = ?",
                [lo.client_order_id],
            ).fetchone()
            assert row2["status"] == "filled"
            assert row2["cancel_reason"] == "rest_fill_sync"
            assert lo.client_order_id not in inner.live_orders
        finally:
            await live.aclose()

    asyncio.run(scenario())


def test_live_weather_open_cutoff_cli_buffer_and_disagreement_guards():
    import datetime as dt
    from pmbot.engines import weather_anchor
    from pmbot.sbe_demo import select_weather_execution_candidates

    cfg = LiveSBEConfig(env="demo", bankroll_usd=250.0)
    assert cfg.weather_open_max_remaining_hours == pytest.approx(2.0)
    assert cfg.weather_max_quotes_per_event == 1
    assert cfg.weather_cli_rounding_buffer_f == pytest.approx(1.0)
    assert cfg.weather_max_market_disagreement == pytest.approx(0.12)

    b_t57 = weather_anchor.WeatherBracket("KXHIGHNY-26DEC16-T57", "KXHIGHNY-26DEC16", "KXHIGHNY", "high", "less", None, 57.0, 0.17, 0.19)
    assert weather_anchor.evaluate_hard_bound(b_t57, observed_max_f=57.02, cli_rounding_buffer_f=cfg.weather_cli_rounding_buffer_f).state == "open"
    assert weather_anchor.evaluate_hard_bound(b_t57, observed_max_f=57.60, cli_rounding_buffer_f=cfg.weather_cli_rounding_buffer_f).state == "dead"

    sig_open = weather_anchor.WeatherSignal(
        ticker="KXHIGHMIA-26DEC16-B73.5",
        event_ticker="KXHIGHMIA-26DEC16",
        series_ticker="KXHIGHMIA",
        icao="KMIA",
        strike_type="between",
        floor_strike=73.0,
        cap_strike=74.0,
        fair_prob=0.01,
        market_bid=0.03,
        market_ask=0.05,
        edge_vs_mid=-0.03,
        hard_bound_state="open",
        is_stale_quote=False,
        favorite_side="no",
        favorite_maker_bid=0.95,
        favorite_ev_per_contract=0.04,
        lip_reward_day=0.0,
    )
    sig_dead = weather_anchor.WeatherSignal(
        ticker="KXHIGHMIA-26DEC16-B65.5",
        event_ticker="KXHIGHMIA-26DEC16",
        series_ticker="KXHIGHMIA",
        icao="KMIA",
        strike_type="between",
        floor_strike=65.0,
        cap_strike=66.0,
        fair_prob=0.0,
        market_bid=0.04,
        market_ask=0.06,
        edge_vs_mid=-0.05,
        hard_bound_state="dead",
        is_stale_quote=True,
        favorite_side="no",
        favorite_maker_bid=0.94,
        favorite_ev_per_contract=0.06,
        lip_reward_day=0.0,
    )
    rep = weather_anchor.WeatherEventReport(
        event_ticker="KXHIGHMIA-26DEC16",
        series_ticker="KXHIGHMIA",
        icao="KMIA",
        target_date=dt.date(2026, 12, 16),
        observed_max_f=68.0,
        observed_min_f=61.0,
        forecast_rem_max_f=70.0,
        forecast_rem_min_f=68.0,
        remaining_hours=4.2,
        sigma_f=1.5,
        signals=[sig_open, sig_dead],
    )
    cands = select_weather_execution_candidates(
        [rep],
        max_remaining_hours=cfg.weather_max_remaining_hours,
        open_max_remaining_hours=cfg.weather_open_max_remaining_hours,
        max_market_disagreement=cfg.weather_max_market_disagreement,
    )
    assert [c[0].ticker for c in cands] == ["KXHIGHMIA-26DEC16-B65.5"]


def test_sbe_live_run_while_halted_monitors_read_only_without_closed_db_crash(tmp_path):
    pem = _pem()
    db = tmp_path / "halted_restart.sqlite"
    g = LiveRiskGuard(db, initial_bankroll_usd=250.0, max_drawdown=0.20, daily_loss_limit=0.08)
    g.halt("daily_loss: equity 204.35 < day floor 208.45 (8% below 226.57)")
    g.close()

    mutating_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method in ("POST", "DELETE", "PUT"):
            mutating_calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"orders": []})

    class StubClient(KalshiClient):
        def balance(self):
            return {
                "balance_breakdown": [{"exchange_index": 0, "balance": "142.5800"}],
                "portfolio_value_dollars": "65.0500",
            }

        def orders(self, **kwargs):
            return []

        def fills(self, **kwargs):
            return []

        def positions(self):
            return []

    async def scenario() -> dict:
        sc = StubClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(
            env="demo",
            db_path=str(db),
            bankroll_usd=250.0,
            duration_s=0.05,
        )
        runner = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        return await runner.run()

    res = asyncio.run(scenario())
    assert res["started"] is False
    assert res["env"] == "demo"
    assert "daily_loss" in str(res["halted_reason"])
    assert res["peak_equity_usd"] == pytest.approx(250.0)
    assert mutating_calls == []

    st = sbe_live_status(db)
    assert st["available"] is True
    assert "daily_loss" in str(st["halted_reason"])
    assert st["latest_equity"] is not None
    assert st["latest_equity"]["cash_usd"] == pytest.approx(142.58)
    assert st["latest_equity"]["positions_marked_usd"] == pytest.approx(65.05)
    assert st["latest_equity"]["equity_usd"] == pytest.approx(207.63)


def test_lease_renewal_sends_both_total_count_and_yes_book_price(tmp_path):
    from pmbot.sbe_demo import _LiveOrder

    pem = _pem()
    amend_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/amend"):
            amend_bodies.append(json.loads(request.content.decode()))
            return httpx.Response(200, json={"order": {"order_id": "ok"}})
        return httpx.Response(200, json={"orders": []})

    async def scenario() -> int:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "lease_amend.sqlite"), bankroll_usd=250.0)
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        inner = live.build_execution_runner()
        try:
            now_ts = 1_800_000_000.0
            inner.live_orders["sbel-lip-no"] = _LiveOrder(
                client_order_id="sbel-lip-no",
                exchange_order_id="ex-no-1",
                engine="lip",
                ticker="KXMKT-NO",
                side="no",
                price=0.85,
                contracts=17.0,
                remaining=12.0,
                closing=False,
                placed_ts=now_ts - 600.0,
                expires_ts=now_ts + 60.0,
            )
            inner.live_orders["sbel-wth-yes"] = _LiveOrder(
                client_order_id="sbel-wth-yes",
                exchange_order_id="ex-yes-1",
                engine="wth",
                ticker="KXMKT-YES",
                side="yes",
                price=0.87,
                contracts=15.0,
                remaining=15.0,
                closing=False,
                placed_ts=now_ts - 600.0,
                expires_ts=now_ts + 60.0,
            )
            return await inner._renew_due_leases_once(now_ts=now_ts)
        finally:
            inner.store.close()
            await live.aclose()

    renewed = asyncio.run(scenario())
    assert renewed == 2
    by_ticker = {b["ticker"]: b for b in amend_bodies}
    assert by_ticker["KXMKT-NO"]["side"] == "ask"
    assert by_ticker["KXMKT-NO"]["count"] == "17.00"
    assert by_ticker["KXMKT-NO"]["price"] == "0.1500"
    assert by_ticker["KXMKT-YES"]["side"] == "bid"
    assert by_ticker["KXMKT-YES"]["count"] == "15.00"
    assert by_ticker["KXMKT-YES"]["price"] == "0.8700"


def test_live_runner_disables_weather_ladder_disagreement_gate_by_default(tmp_path):
    pem = _pem()
    cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "live_ladder.sqlite"), bankroll_usd=250.0)
    assert cfg.weather_max_ladder_disagreement is None

    async def scenario() -> None:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(
            DEMO,
            key_id="k",
            private_key_pem=pem,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"orders": []})),
        )
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        inner = live.build_execution_runner()
        try:
            assert inner.cfg.weather_max_ladder_disagreement is None
        finally:
            inner.store.close()
            await live.aclose()

    asyncio.run(scenario())


def test_live_runner_caps_lip_to_one_market_per_family(tmp_path):
    pem = _pem()
    cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "live_fam.sqlite"), bankroll_usd=250.0)
    assert cfg.lp_max_markets_per_family == 1

    async def scenario() -> None:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(
            DEMO,
            key_id="k",
            private_key_pem=pem,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"orders": []})),
        )
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        inner = live.build_execution_runner()
        try:
            assert inner.cfg.lp_max_markets_per_family == 1
            assert inner._build_prod_lp_cfg().get("max_markets_per_family") == 1
        finally:
            inner.store.close()
            await live.aclose()

    asyncio.run(scenario())


def test_live_runner_denylists_bursty_lip_families_by_default(tmp_path):
    from pmbot import catalog, lp

    pem = _pem()
    cfg = LiveSBEConfig(env="demo", db_path=str(tmp_path / "live_deny.sqlite"), bankroll_usd=250.0)
    expected = ("KXRT-", "KXTRUTHSOCIAL-", "KXAPRPOTUS-", "KXTRUMPPHOTO-")
    assert cfg.lp_exclude_families == expected

    async def scenario() -> None:
        sc = KalshiClient(DEMO, key_id="k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(
            DEMO,
            key_id="k",
            private_key_pem=pem,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"orders": []})),
        )
        live = SBELiveRunner(cfg, sync_client=sc, executor=ex)
        inner = live.build_execution_runner()
        try:
            assert inner.cfg.lp_exclude_families == expected
            lp_cfg = inner._build_prod_lp_cfg()
            assert lp_cfg.get("exclude_families") == list(expected)
            now_ts = 1_800_000_000.0
            for ticker, blocked in (
                ("KXRT-JUM-30", True),
                ("KXTRUTHSOCIAL-26DEC24-1", True),
                ("KXAPRPOTUS-26DEC28", True),
                ("KXTRUMPPHOTO-26DEC24", True),
                ("KXCLEAN-26DEC31", False),
            ):
                prog = lp.Program(
                    ticker=ticker,
                    series_ticker=ticker.split("-", 1)[0],
                    reward_day=100.0,
                    target=100.0,
                    discount=0.9,
                    start_ts=now_ts - 3600.0,
                    end_ts=now_ts + 86400.0 * 7,
                )
                quote = catalog.Quote(
                    ticker=ticker,
                    event_ticker=ticker,
                    series_ticker=ticker.split("-", 1)[0],
                    category="Economics",
                    fee_type="quadratic",
                    fee_multiplier=1.0,
                    title="t",
                    yes_sub_title="y",
                    mutually_exclusive=False,
                    n_event_markets=1,
                    yes_bid=0.45,
                    yes_ask=0.48,
                    yes_bid_size=50.0,
                    yes_ask_size=50.0,
                    last_price=0.46,
                    volume=100.0,
                    volume_24h=100.0,
                    open_interest=100.0,
                    open_ts=now_ts - 86400.0,
                    close_ts=now_ts + 86400.0 * 10,
                    expected_expiration_ts=now_ts + 86400.0 * 10,
                    can_close_early=False,
                    rules="",
                    price_ranges=[(0.01, 0.99, 0.01)],
                    previous_price=0.46,
                    exchange_index=0,
                )
                reasons = lp.market_reasons(prog, quote, lp_cfg, now_ts)
                assert ("family_paused" in reasons) is blocked
        finally:
            inner.store.close()
            await live.aclose()

    asyncio.run(scenario())


