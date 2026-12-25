from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot.engines import crypto_pricer, rfq_pricer, weather_anchor
from pmbot.kalshi import sbe
from pmbot.kalshi.async_exec import AsyncKalshiExecutor, DEMO, PROD
from pmbot.kalshi.client import API_PREFIX, KalshiClient
from pmbot.sbe_demo import (
    DemoGateConfig,
    DemoGateStore,
    SBEDemoGateRunner,
    compute_logit_closing_offer,
    filter_crypto_surface_with_replay_gates,
    is_market_quiet_for_entry,
    pick_engine1_side_with_optimism_tax,
    sbe_demo_status,
    select_weather_execution_candidates,
    shade_rfq_for_winners_curse,
)


def _pem() -> bytes:
    priv = Ed25519PrivateKey.generate()
    return priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def test_demo_gate_refuses_prod_client(tmp_path):
    pem = _pem()
    prod_client = KalshiClient(PROD, key_id="k", private_key_pem=pem)
    demo_exec = AsyncKalshiExecutor(DEMO, key_id="k", private_key_pem=pem)
    try:
        with pytest.raises(ValueError, match="non-DEMO"):
            SBEDemoGateRunner(
                DemoGateConfig(db_path=str(tmp_path / "d.sqlite")),
                sync_client=prod_client,
                executor=demo_exec,
            )
    finally:
        prod_client.close()
        asyncio.run(demo_exec.aclose())


def test_optimism_tax_prefers_no_side():
    # Mid 0.35 (typical single-name YES longshot): picks NO at 0.64 instead of YES at 0.34
    assert pick_engine1_side_with_optimism_tax(0.34, 0.36) == ("no", 0.64)
    # Mid 0.72 (strong favorite): allows YES if NO is near lower band or YES strongly dominates
    assert pick_engine1_side_with_optimism_tax(0.70, 0.74) == ("yes", 0.70)
    # Below floor on both sides -> None
    assert pick_engine1_side_with_optimism_tax(0.05, 0.96) is None


def test_logit_closing_offer_and_rfq_winners_curse_shading():
    # Holding 100 YES at mid 0.50 -> sells YES (= buys NO) slightly shaded above 0.50
    close_side, close_price = compute_logit_closing_offer(0.50, "yes", 100.0, gamma=0.006)
    assert close_side == "no"
    assert 0.55 <= close_price <= 0.70

    # Near tail (mid 0.15), logit shading compresses cleanly vs boundary
    tail_side, tail_price = compute_logit_closing_offer(0.15, "no", 100.0, gamma=0.006)
    assert tail_side == "yes"
    assert 0.15 <= tail_price <= 0.30

    dec = rfq_pricer.RfqQuoteDecision(
        rfq_id="r1",
        should_quote=True,
        yes_bid=0.45,
        no_bid=0.50,
        contracts=10,
        bounds=rfq_pricer.FairValueBounds(2, 0.48, 0.50, 0.52, 0.46, 0.54),
        correlation=rfq_pricer.CorrelationAssessment(True, False, ()),
        ev_yes_conservative=0.02,
        ev_no_conservative=0.02,
        ev_yes_mid=0.03,
        ev_no_mid=0.03,
        max_contracts_yes=10,
        max_contracts_no=10,
        kelly_notional_yes=5.0,
        kelly_notional_no=5.0,
        rejection_reasons=(),
    )
    yb2, nb2, hc2 = shade_rfq_for_winners_curse(dec, leg_count=2, wc_per_extra_leg=0.005)
    assert (yb2, nb2, hc2) == (0.45, 0.50, 0.0)
    yb5, nb5, hc5 = shade_rfq_for_winners_curse(dec, leg_count=5, wc_per_extra_leg=0.005)
    assert hc5 == pytest.approx(0.015)
    assert yb5 == pytest.approx(0.43)
    assert nb5 == pytest.approx(0.48)


def test_crypto_replay_gates_enforce_asset_rvol_pin_and_monotonicity():
    def _opp(ticker: str, strike: float, bid: float, ask: float, edge: float = 0.08) -> crypto_pricer.LipQuoteOpportunity:
        return crypto_pricer.LipQuoteOpportunity(
            ticker=ticker,
            event_ticker="KXBTCD-TEST",
            series_ticker="KXBTCD",
            strike=strike,
            fair_prob=0.5 * (bid + ask) + edge,
            market_bid=bid,
            market_ask=ask,
            edge_vs_mid=edge,
            delta=0.0005,
            delta_cancel_usd=40.0,
            maker_fee_rate=0.0,
            lip_reward_day=0.0,
            implied_vol=1.30,
            yes_bid_size=50.0,
            yes_ask_size=50.0,
        )

    # Good BTC surface: rv=0.95 >= 0.80, tau=3000s (outside pin zone), monotone ladder
    surf_ok = crypto_pricer.EventVolSurface(
        event_ticker="KXBTCD-TEST",
        series_ticker="KXBTCD",
        index_id="BRTI",
        spot=50000.0,
        tau_sec=3000.0,
        realized_vol=0.95,
        atm_implied_vol=1.30,
        strike_vols={},
        anomalies=[],
        opportunities=[
            _opp("T1", 49000.0, 0.82, 0.84),
            _opp("T2", 50000.0, 0.50, 0.52),
            _opp("T3", 51000.0, 0.18, 0.20),
        ],
    )
    approved = filter_crypto_surface_with_replay_gates(surf_ok)
    assert len(approved) == 3

    # Low realized vol (< 0.80) -> completely blocked
    surf_low_rv = crypto_pricer.EventVolSurface(
        event_ticker="KXBTCD-TEST",
        series_ticker="KXBTCD",
        index_id="BRTI",
        spot=50000.0,
        tau_sec=3000.0,
        realized_vol=0.65,
        atm_implied_vol=1.10,
        strike_vols={},
        anomalies=[],
        opportunities=surf_ok.opportunities,
    )
    assert filter_crypto_surface_with_replay_gates(surf_low_rv) == []

    # Pin-risk zone (tau=900s, strike at spot -> |z|=0 <= 2.0) drops ATM T2 while keeping deep OTM/ITM
    surf_pin = crypto_pricer.EventVolSurface(
        event_ticker="KXBTCD-TEST",
        series_ticker="KXBTCD",
        index_id="BRTI",
        spot=50000.0,
        tau_sec=900.0,
        realized_vol=0.95,
        atm_implied_vol=1.30,
        strike_vols={},
        anomalies=[],
        opportunities=[
            _opp("T_FAR_LOW", 45000.0, 0.85, 0.87),
            _opp("T_PIN_ATM", 50000.0, 0.50, 0.52),
            _opp("T_FAR_HIGH", 55000.0, 0.16, 0.18),
        ],
    )
    kept_tickers = [o.ticker for o, _, _, _ in filter_crypto_surface_with_replay_gates(surf_pin)]
    assert "T_PIN_ATM" not in kept_tickers
    assert "T_FAR_LOW" in kept_tickers and "T_FAR_HIGH" in kept_tickers

    # Non-monotone strike inversion (T_MID=0.20 < T_HIGH=0.60 -> PAVA residual 0.20 >= 0.05) dropped
    surf_inv = crypto_pricer.EventVolSurface(
        event_ticker="KXBTCD-TEST",
        series_ticker="KXBTCD",
        index_id="BRTI",
        spot=50000.0,
        tau_sec=3000.0,
        realized_vol=0.95,
        atm_implied_vol=1.30,
        strike_vols={},
        anomalies=[],
        opportunities=[
            _opp("T1", 49000.0, 0.80, 0.82),
            _opp("T2", 50000.0, 0.19, 0.21),
            _opp("T3", 51000.0, 0.59, 0.61),
        ],
    )
    inv_kept = [o.ticker for o, _, _, _ in filter_crypto_surface_with_replay_gates(surf_inv)]
    assert inv_kept == ["T1"]


def test_demo_gate_runner_order_group_fill_delta_cancel_and_safe_shutdown(tmp_path):
    pem = _pem()
    calls: list[tuple[str, str, dict | None]] = []
    oid_seq = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path.endswith("/order_groups/create"):
            return httpx.Response(201, json={"order_group_id": "og-demo-1"})
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            oid_seq["n"] += 1
            return httpx.Response(201, json={"order": {"order_id": f"ex-{oid_seq['n']}", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    class MarketStubClient(KalshiClient):
        def get(self, path, **params):
            return {
                "markets": [
                    {
                        "ticker": "MKT-A",
                        "status": "active",
                        "yes_bid_dollars": "0.3900",
                        "yes_ask_dollars": "0.4100",
                    }
                ]
            }

    async def scenario() -> dict:
        sc = MarketStubClient(DEMO, key_id="demo-k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="demo-k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = DemoGateConfig(db_path=str(tmp_path / "demo_gate.sqlite"))
        runner = SBEDemoGateRunner(cfg, sync_client=sc, executor=ex)
        runner._shard_balances = {0: 500.0, 2: 500.0}
        try:
            await runner._init_order_group()
            assert runner.order_group_id == "og-demo-1"

            # Place 1 LIP order + 1 crypto order
            lo1 = await runner._place_live_order(engine="lip", ticker="MKT-A", side="no", price=0.60, contracts=5)
            lo2 = await runner._place_live_order(
                engine="cry",
                ticker="KXBTCD-T1",
                side="yes",
                price=0.75,
                contracts=5,
                exchange_index=2,
                index_id="BRTI",
                spot_at_place=50000.0,
                delta_cancel_usd=25.0,
                adverse_sign=-1,
            )
            assert lo1 is not None and lo1.client_order_id.startswith("sbe-lip-")
            assert lo2 is not None and lo2.client_order_id.startswith("sbe-cry-")

            # Adverse CF Benchmarks 5 Hz tick drops BTC by $30 -> triggers delta_cancel on lo2
            runner.handle_feed_event(
                sbe.CfBenchmarks5HzEvent(
                    sid=1, seq=1, sending_ts_ms=0, request_id=None,
                    source_ts_ms=0, received_at_ms=1000, value_usd=49970.0, index_id="BRTI", raw_data="",
                )
            )
            stop = asyncio.Event()
            worker = asyncio.create_task(runner._cancel_worker_loop(stop))
            await asyncio.sleep(0.05)
            stop.set()
            await worker
            assert lo2.client_order_id not in runner.live_orders
            assert lo1.client_order_id in runner.live_orders

            # UserOrderEvent(executed) arriving 1ms BEFORE FillEvent must still trigger logit closing offer!
            runner.handle_main_event(
                sbe.UserOrderEvent(
                    sid=1, seq=2, sending_ts_ms=0, request_id=None, order_id=lo1.exchange_order_id,
                    user_id="u1", exchange_index=0, status="executed", side="ask", outcome_side="no",
                    yes_price=0.40, fill_count=5.0, remaining_count=0.0, initial_count=5.0,
                    taker_fill_cost=0.0, maker_fill_cost=3.0, taker_fees=0.0, maker_fees=0.0,
                    self_trade_prevention_type="taker_at_cross", last_update_reason="filled",
                    created_ts_ms=0, last_updated_ts_ms=2000, expiration_ts_ms=None,
                    subaccount=0, market_ticker="MKT-A", client_order_id=lo1.client_order_id,
                    order_group_id="og-demo-1",
                )
            )
            # Private SBE FillEvent on lo1 records fill and defers closing offer until post-sweep cooldown
            runner.handle_main_event(
                sbe.FillEvent(
                    sid=1, seq=3, sending_ts_ms=0, request_id=None, exchange_index=0,
                    event_ts_ms=2001, yes_price=0.40, count=5.0, fee_cost=0.0, post_position=-5.0,
                    is_taker=False, side="ask", purchased_side="no", action="buy", subaccount=0,
                    trade_id="tr-1", order_id=lo1.exchange_order_id, market_ticker="MKT-A",
                    client_order_id=lo1.client_order_id,
                )
            )
            await asyncio.sleep(0.05)
            assert runner.fills_received == 1
            assert not any(o.engine == "cls" and o.closing for o in runner.live_orders.values())
            assert "MKT-A" in runner._last_opening_fill_ts

            # Once cooldown elapses, _unwind_open_inventory places the safe passive closing offer
            runner._last_opening_fill_ts["MKT-A"] -= cfg.unwind_cooldown_s + 5.0
            await runner._unwind_open_inventory({"MKT-A": -5.0})
            assert any(o.engine == "cls" and o.closing for o in runner.live_orders.values())

            # Shutdown deletes ONLY our order group + cancels our orders (NEVER account-wide cancel_all!)
            await runner.shutdown_own_orders()
            assert len(runner.live_orders) == 0
            return sbe_demo_status(cfg.db_path)
        finally:
            await ex.aclose()
            sc.close()
            runner.store.close()

    summary = asyncio.run(scenario())
    # Verify account-wide DELETE /portfolio/events/orders was NEVER called
    assert not any(m == "DELETE" and p == f"{API_PREFIX}/portfolio/events/orders" for m, p, _ in calls)
    assert any(m == "DELETE" and p.endswith("/order_groups/og-demo-1") for m, p, _ in calls)
    assert summary["fills"]["count"] == 1
    assert summary["orders_by_status"].get("filled", 0) == 1
    assert summary["orders_by_status"].get("cancelled", 0) >= 2


def test_ws_idle_timeout_forces_zombie_reconnect():
    from pmbot.kalshi.ws import KalshiSBEStream, SUBPROTOCOL

    connects = {"n": 0}

    class FakeZombieWS:
        subprotocol = SUBPROTOCOL

        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.sent: list[str] = []
            self.closed = False
            self._reads = 0

        async def send(self, msg: str) -> None:
            self.sent.append(msg)

        async def recv(self):
            self._reads += 1
            if self.idx == 1:
                if self._reads == 1:
                    return json.dumps({"type": "subscribed", "id": 1, "sid": 1, "msg": {"channel": "communications"}})
                # Zombie socket: hangs silently forever without closing TCP!
                await asyncio.sleep(5.0)
            # Second connection delivers fresh control message cleanly
            if self._reads == 1:
                return json.dumps({"type": "subscribed", "id": 2, "sid": 1, "msg": {"channel": "communications"}})
            await asyncio.sleep(5.0)

        async def close(self) -> None:
            self.closed = True

    sockets: list[FakeZombieWS] = []

    async def fake_connect(*args, **kwargs):
        connects["n"] += 1
        ws = FakeZombieWS(connects["n"])
        sockets.append(ws)
        return ws

    async def run() -> int:
        c = KalshiClient(DEMO, key_id="k", private_key_pem=_pem())
        try:
            stream = KalshiSBEStream(
                c,
                env="demo",
                endpoint="external-api-ws",
                idle_timeout_s=0.05,
                backoff_base=0.01,
                backoff_max=0.02,
                connect_fn=fake_connect,
            )
            async with stream:
                await stream.subscribe(["communications"])
                got = []
                async for ev in stream:
                    got.append(ev)
                    if len(got) >= 2:
                        break
            return stream.idle_reconnects
        finally:
            c.close()

    reconnects = asyncio.run(run())
    assert connects["n"] == 2
    assert reconnects == 1
    assert sockets[0].closed is True
    # Resubscribed automatically after zombie reconnect
    assert any('"communications"' in m for m in sockets[1].sent)


def test_demo_gate_rest_fill_backfill_and_inventory_bankroll_cap(tmp_path):
    pem = _pem()
    db_path = tmp_path / "backfill.sqlite"

    class StubClient(KalshiClient):
        def orders(self, **params):
            return iter([])

        def balance(self):
            return {"balance_breakdown": [{"exchange_index": 0, "balance": "100.0000"}]}

        def positions(self, **params):
            return iter([{"ticker": "MKT-HOLD", "position_fp": "-50.00"}])

        def get(self, path, **params):
            return {"markets": []}

        def fills(self, **params):
            return iter(
                [
                    {
                        "fill_id": "f-rest-1",
                        "order_id": "ex-1",
                        "ticker": "MKT-HOLD",
                        "outcome_side": "no",
                        "no_price_dollars": "0.8000",
                        "count_fp": "50.00",
                        "fee_cost": "0.0000",
                        "ts": 1796970000,
                    }
                ]
            )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"order": {"order_id": "ex-1", "status": "resting"}})

    async def run() -> None:
        sc = StubClient(DEMO, key_id="demo-k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="demo-k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = DemoGateConfig(db_path=str(db_path), bankroll_usd=40.0, min_free_cash_usd=25.0)
        runner = SBEDemoGateRunner(cfg, sync_client=sc, executor=ex)
        runner._shard_balances = {0: 100.0}
        try:
            lo = await runner._place_live_order(engine="lip", ticker="MKT-HOLD", side="no", price=0.80, contracts=50)
            assert lo is not None
            # Missed WS fill is caught by REST reconcile backfill
            await runner._reconcile_once()
            assert runner.fills_received == 1
            assert runner.fills_rest_synced == 1
            assert runner.net_positions["MKT-HOLD"] == pytest.approx(-50.0)
            assert runner._total_open_inventory_cost() == pytest.approx(40.0)
            # Second reconcile is idempotent (no duplicate fill)
            await runner._reconcile_once()
            assert runner.fills_received == 1
            # Bankroll cap exhausted ($40 inv_cost == $40 bankroll_usd) -> deployable == 0
            assert max(0.0, runner.cfg.bankroll_usd - runner._total_open_inventory_cost()) == pytest.approx(0.0)
        finally:
            await ex.aclose()
            sc.close()
            runner.store.close()

    asyncio.run(run())
    # Persistence across restart: a fresh runner reloads inventory cost & skips held market
    sc2 = StubClient(DEMO, key_id="demo-k", private_key_pem=pem)
    ex2 = AsyncKalshiExecutor(DEMO, key_id="demo-k", private_key_pem=pem, transport=httpx.MockTransport(handler))
    runner2 = SBEDemoGateRunner(DemoGateConfig(db_path=str(db_path), bankroll_usd=40.0), sync_client=sc2, executor=ex2)
    try:
        assert runner2.net_positions["MKT-HOLD"] == pytest.approx(-50.0)
        assert runner2._total_open_inventory_cost() == pytest.approx(40.0)
    finally:
        asyncio.run(ex2.aclose())
        sc2.close()
        runner2.store.close()


def test_demo_gate_unwind_open_inventory_places_post_only_logit_closing_offers(tmp_path):
    pem = _pem()
    db_path = tmp_path / "unwind.sqlite"
    placed_payloads: list[dict] = []

    class UnwindClient(KalshiClient):
        def get(self, path, **params):
            return {
                "markets": [
                    {
                        "ticker": "MKT-OPEN-NO",
                        "yes_bid_dollars": "0.4800",
                        "yes_ask_dollars": "0.5200",
                    }
                ]
            }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/portfolio/events/orders"):
            body = json.loads(request.content.decode())
            placed_payloads.append(body)
            return httpx.Response(201, json={"order": {"order_id": f"ex-cls-{len(placed_payloads)}", "status": "resting"}})
        return httpx.Response(200, json={"orders": []})

    async def run() -> None:
        sc = UnwindClient(DEMO, key_id="demo-k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="demo-k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = DemoGateConfig(db_path=str(db_path), contracts_per_side=10, min_contracts=2, max_closing_offers=6)
        runner = SBEDemoGateRunner(cfg, sync_client=sc, executor=ex)
        try:
            # Locally holding -20 NO on MKT-OPEN-NO, +15 YES on MKT-SETTLED, and -4 NO on hold-to-settlement Weather
            runner._record_fill_inventory("MKT-OPEN-NO", "no", 0.50, 20.0)
            runner._record_fill_inventory("MKT-SETTLED", "yes", 0.40, 15.0)
            runner._record_fill_inventory("KXHIGHCHI-26DEC11-T41", "no", 0.95, 4.0)
            # Exchange confirms -7 NO remaining on MKT-OPEN-NO, -4 NO on weather, and 0 on MKT-SETTLED
            await runner._unwind_open_inventory({"MKT-OPEN-NO": -7.0, "KXHIGHCHI-26DEC11-T41": -4.0})
            # Settled position is cleared; weather hold-to-settlement is NOT unwound
            assert runner.net_positions["MKT-SETTLED"] == 0.0
            assert "MKT-SETTLED" not in runner.open_inventory_cost
            assert runner.net_positions["KXHIGHCHI-26DEC11-T41"] == pytest.approx(-4.0)
            # Closing offer placed on YES (V2 book side="bid" to offset NO), post_only=True, capped at min(20, 7, 10) == 7
            assert len(placed_payloads) == 1
            p = placed_payloads[0]
            assert p["ticker"] == "MKT-OPEN-NO"
            assert p["side"] == "bid"
            assert p["post_only"] is True
            assert float(p["count"]) == pytest.approx(7.0)
            assert 0.02 <= float(p["price"]) <= 0.51
            # Second unwind pass does not duplicate an active closing offer
            await runner._unwind_open_inventory({"MKT-OPEN-NO": -7.0})
            assert len(placed_payloads) == 1
        finally:
            await ex.aclose()
            sc.close()
            runner.store.close()

    asyncio.run(run())


def test_pre_entry_quietness_filter_and_weather_execution_selector():
    # Quiet market passes
    quiet_mkt = {
        "volume_24h_fp": "450.00",
        "yes_bid_dollars": "0.3400",
        "yes_ask_dollars": "0.3600",
        "previous_price_dollars": "0.3300",
    }
    assert is_market_quiet_for_entry(quiet_mkt, last_trade_ts=1000.0, now_ts=1500.0, min_quiet_s=300.0) is True
    # Recent WS trade within 300s -> blocked
    assert is_market_quiet_for_entry(quiet_mkt, last_trade_ts=1350.0, now_ts=1500.0, min_quiet_s=300.0) is False
    # Heavy 24h turnover -> blocked
    noisy_vol = dict(quiet_mkt, volume_24h_fp="2500.00")
    assert is_market_quiet_for_entry(noisy_vol) is False
    # Large intraday move (> 8c) -> blocked
    moved = dict(quiet_mkt, previous_price_dollars="0.2000")
    assert is_market_quiet_for_entry(moved) is False

    import datetime as dt

    def _wsig(ticker: str, state: str, side: str, bid: float, ev: float, yb: float = 0.01, ya: float = 0.03):
        return weather_anchor.WeatherSignal(
            ticker=ticker,
            event_ticker="KXHIGHNY-26DEC11",
            series_ticker="KXHIGHNY",
            icao="KNYC",
            strike_type="less",
            floor_strike=None,
            cap_strike=47.0,
            fair_prob=0.0 if side == "no" else 0.99,
            market_bid=yb,
            market_ask=ya,
            edge_vs_mid=-0.02,
            hard_bound_state=state,  # type: ignore[arg-type]
            is_stale_quote=True,
            favorite_side=side,  # type: ignore[arg-type]
            favorite_maker_bid=bid,
            favorite_ev_per_contract=ev,
            lip_reward_day=0.0,
        )

    rep_late = weather_anchor.WeatherEventReport(
        event_ticker="KXHIGHNY-26DEC11",
        series_ticker="KXHIGHNY",
        icao="KNYC",
        target_date=dt.date(2026, 12, 11),
        observed_max_f=50.0,
        observed_min_f=38.0,
        forecast_rem_max_f=49.0,
        forecast_rem_min_f=42.0,
        remaining_hours=2.5,
        sigma_f=1.2,
        signals=[
            _wsig("WTH-OPEN", "open", "no", 0.90, 0.030, yb=0.08, ya=0.11),
            _wsig("WTH-DEAD", "dead", "no", 0.98, 0.020, yb=0.01, ya=0.03),
            # Finished dead book (YES 0.00/0.01 => NO bid 0.99 > our 0.98 bid): must skip to avoid dead capital lockup
            _wsig("WTH-BEHIND-99", "dead", "no", 0.98, 0.020, yb=0.00, ya=0.01),
            _wsig("WTH-LOWEV", "dead", "no", 0.98, 0.003),
            # ASOS sensor glitch: model claims locked YES (0.99) while live market trades at 0.30!
            _wsig("WTH-GLITCH", "locked", "yes", 0.95, 0.040, yb=0.29, ya=0.31),
        ],
    )
    rep_early = weather_anchor.WeatherEventReport(
        event_ticker="KXHIGHNY-26DEC12",
        series_ticker="KXHIGHNY",
        icao="KNYC",
        target_date=dt.date(2026, 12, 12),
        observed_max_f=None,
        observed_min_f=None,
        forecast_rem_max_f=50.0,
        forecast_rem_min_f=38.0,
        remaining_hours=24.0,
        sigma_f=2.5,
        signals=[_wsig("WTH-TOMORROW", "open", "no", 0.95, 0.040)],
    )
    selected = select_weather_execution_candidates([rep_early, rep_late])
    # Early-day tomorrow market and low-EV signal excluded; hard-bound DEAD ranked ahead of OPEN
    assert [s.ticker for s, _, _, _ in selected] == ["WTH-DEAD", "WTH-OPEN"]
    assert selected[0][1:] == ("no", 0.98, 0.020)


def test_demo_rfq_game_exposure_tracker_lifecycle(tmp_path):
    pem = _pem()
    db_path = tmp_path / "demo_rfq_cap.sqlite"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"orders": []})

    async def run() -> None:
        sc = KalshiClient(DEMO, key_id="demo-k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="demo-k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        cfg = DemoGateConfig(
            db_path=str(db_path),
            rfq=rfq_pricer.RfqPricerConfig(
                bankroll_usd=500.0,
                max_notional_per_rfq_usd=25.0,
                max_bankroll_pct_per_rfq=0.05,
                max_bankroll_pct_per_game=0.01,
            ),
        )
        runner = SBEDemoGateRunner(cfg, sync_client=sc, executor=ex)
        try:
            legs_a = [
                rfq_pricer.LegQuote("IND-S", "KXNCAAFSPREAD-26DEC18INDBYU", "Sports", "yes", 0.50, 0.52, 500.0),
                rfq_pricer.LegQuote("FED-1", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 500.0),
            ]
            legs_b = [
                rfq_pricer.LegQuote("IND-T", "KXNCAAFTOTAL-26DEC18INDBYU", "Sports", "yes", 0.50, 0.52, 500.0),
                rfq_pricer.LegQuote("WTH-1", "KXHIGHNY-26DEC18", "Climate and Weather", "yes", 0.70, 0.72, 500.0),
            ]
            legs_other = [
                rfq_pricer.LegQuote("ALA-S", "KXNCAAFSPREAD-26DEC18CINALA", "Sports", "yes", 0.50, 0.52, 500.0),
                rfq_pricer.LegQuote("FED-1", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 500.0),
            ]

            r1 = rfq_pricer.RfqRequest("demo-rfq-1", legs_a, allowed_leg_misses=0, contracts=5, market_ticker="MVE-D1", created_ts=1000.0)
            r2 = rfq_pricer.RfqRequest("demo-rfq-2", legs_b, allowed_leg_misses=0, contracts=5, market_ticker="MVE-D2", created_ts=1001.0)
            r_other = rfq_pricer.RfqRequest("demo-rfq-other", legs_other, allowed_leg_misses=0, contracts=5, market_ticker="MVE-D3", created_ts=1002.0)

            d1 = runner.evaluate_rfq_quote(r1, now_ts=1000.0)
            assert d1.should_quote is True
            assert runner.rfq_game_exposure.exposure_for("26DEC18INDBYU") == pytest.approx(d1.max_loss_usd)

            d2_cap = runner.evaluate_rfq_quote(r2, now_ts=1001.0)
            assert d2_cap.should_quote is False
            assert "game_exposure_cap" in d2_cap.rejection_reasons
            assert runner.rfq_game_capped == 1

            assert runner.evaluate_rfq_quote(r_other, now_ts=1002.0).should_quote is True

            runner.handle_main_event(
                sbe.RfqDeletedEvent(
                    sid=1,
                    seq=2,
                    sending_ts_ms=1003000,
                    request_id=0,
                    rfq_id="demo-rfq-1",
                    market_ticker="MVE-D1",
                    event_ticker="EV-D1",
                    rfq_batch_id="",
                    creator_id="a" * 64,
                    deleted_ts_ns=1003000000000,
                    contracts=5.0,
                    target_cost=None,
                )
            )
            assert runner.rfq_game_exposure.exposure_for("26DEC18INDBYU") == 0.0

            d2_ok = runner.evaluate_rfq_quote(r2, now_ts=1004.0)
            assert d2_ok.should_quote is True
            runner.handle_main_event(
                sbe.QuoteExecutedEvent(
                    sid=1,
                    seq=3,
                    sending_ts_ms=1005000,
                    request_id=0,
                    quote_id="q-1",
                    rfq_id="demo-rfq-2",
                    order_id="o-1",
                    client_order_id="",
                    market_ticker="MVE-D2",
                    rfq_batch_id="",
                    quote_creator_id="b" * 64,
                    rfq_creator_id="a" * 64,
                    executed_ts_ns=1005000000000,
                    subaccount=0,
                )
            )
            assert runner.rfq_game_exposure.held_count == 1
            assert runner._sync_rfq_held_settlements({"MVE-D2": -5.0}, now_ts=1050.0) == 0
            assert runner.rfq_game_exposure.exposure_for("26DEC18INDBYU") == pytest.approx(d2_ok.max_loss_usd)
            assert runner._sync_rfq_held_settlements({}, now_ts=1050.0) == 1
            assert runner.rfq_game_exposure.exposure_for("26DEC18INDBYU") == 0.0
        finally:
            await ex.aclose()
            sc.close()
            runner.store.close()

    asyncio.run(run())


def test_weather_ladder_disagreement_skips_miami_shape_event():
    import datetime as dt

    assert DemoGateConfig().weather_max_ladder_disagreement == pytest.approx(0.12)

    station = weather_anchor.STATIONS_BY_ICAO["KMIA"]
    target_date = dt.date(2026, 12, 16)
    _, end_ts = weather_anchor.climate_day_window_utc(target_date, station.lst_utc_offset_hours)
    now_ts = end_ts - 4.0 * 3600.0
    summary = weather_anchor.DailyObservationSummary(
        icao="KMIA",
        target_date=target_date,
        observed_max_f=69.0,
        observed_min_f=64.0,
        latest_temp_f=68.5,
        latest_obs_ts=now_ts - 300.0,
        obs_count=18,
        has_24h_summary=False,
        total_precip_in=0.0,
    )
    forecast_hourly = [(now_ts + 3600.0, 70.0)]
    brackets = [
        weather_anchor.WeatherBracket("KXHIGHMIA-26DEC16-B73.5", "KXHIGHMIA-26DEC16", "KXHIGHMIA", "high", "between", 73.0, 74.0, 0.03, 0.08),
        weather_anchor.WeatherBracket("KXHIGHMIA-26DEC16-B71.5", "KXHIGHMIA-26DEC16", "KXHIGHMIA", "high", "between", 71.0, 72.0, 0.88, 0.95),
        weather_anchor.WeatherBracket("KXHIGHMIA-26DEC16-T75", "KXHIGHMIA-26DEC16", "KXHIGHMIA", "high", "greater", 75.0, None, 0.0, 0.01),
    ]
    rep = weather_anchor.evaluate_weather_event(
        brackets,
        station,
        target_date,
        summary,
        now_ts=now_ts,
        forecast_hourly=forecast_hourly,
    )
    sig_735 = next(s for s in rep.signals if s.ticker.endswith("B73.5"))
    sig_715 = next(s for s in rep.signals if s.ticker.endswith("B71.5"))
    expected_gap = max(
        abs(sig_735.fair_prob - 0.5 * (0.03 + 0.08)),
        abs(sig_715.fair_prob - 0.5 * (0.88 + 0.95)),
    )
    assert rep.ladder_gap == pytest.approx(expected_gap)
    assert rep.ladder_gap > 0.50

    assert (
        select_weather_execution_candidates(
            [rep],
            open_max_remaining_hours=None,
            max_market_disagreement=0.12,
            max_ladder_disagreement=0.12,
        )
        == []
    )
    unfiltered = select_weather_execution_candidates(
        [rep],
        open_max_remaining_hours=None,
        max_market_disagreement=0.12,
        max_ladder_disagreement=None,
    )
    assert [s.ticker for s, _, _, _ in unfiltered] == ["KXHIGHMIA-26DEC16-B73.5"]

    one_sided_rep = weather_anchor.evaluate_weather_event(
        [weather_anchor.WeatherBracket("KXHIGHMIA-26DEC16-T75", "KXHIGHMIA-26DEC16", "KXHIGHMIA", "high", "greater", 75.0, None, 0.0, 0.01)],
        station,
        target_date,
        summary,
        now_ts=now_ts,
        forecast_hourly=forecast_hourly,
    )
    assert one_sided_rep.ladder_gap == 0.0


def test_lease_renew_failed_logs_repr_when_exception_message_is_empty(tmp_path):
    from pmbot.sbe_demo import _LiveOrder

    pem = _pem()
    db_path = tmp_path / "lease_err.sqlite"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("")

    async def run() -> None:
        sc = KalshiClient(DEMO, key_id="demo-k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="demo-k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        runner = SBEDemoGateRunner(DemoGateConfig(db_path=str(db_path)), sync_client=sc, executor=ex)
        try:
            now_ts = 1_800_000_000.0
            runner.live_orders["sbe-lip-timeout"] = _LiveOrder(
                client_order_id="sbe-lip-timeout",
                exchange_order_id="ex-timeout",
                engine="lip",
                ticker="KXMKT-TO",
                side="no",
                price=0.25,
                contracts=10.0,
                remaining=10.0,
                closing=False,
                placed_ts=now_ts - 600.0,
                expires_ts=now_ts + 60.0,
            )
            renewed = await runner._renew_due_leases_once(now_ts=now_ts)
            assert renewed == 0
            row = runner.store.con.execute(
                "SELECT detail FROM sbe_demo_events WHERE kind='lease_renew_failed' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            assert row is not None
            payload = json.loads(row["detail"])
            assert "ReadTimeout" in payload["err"]
        finally:
            await ex.aclose()
            sc.close()
            runner.store.close()

    asyncio.run(run())


def test_lp_family_counts_include_held_inventory(tmp_path):
    pem = _pem()
    db_path = tmp_path / "fam_held.sqlite"
    sc = KalshiClient(DEMO, key_id="demo-k", private_key_pem=pem)
    ex = AsyncKalshiExecutor(
        DEMO,
        key_id="demo-k",
        private_key_pem=pem,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"orders": []})),
    )
    runner = SBEDemoGateRunner(
        DemoGateConfig(db_path=str(db_path), lp_max_markets_per_family=1),
        sync_client=sc,
        executor=ex,
    )
    try:
        runner.net_positions["KXRT-JUM-30"] = -50.0
        runner.net_positions["KXPRECIPNIGHTSWEEKENDS-01DEC26-01JUN27-SEA"] = -22.0
        runner.net_positions["KXDUST-26DEC-A"] = -0.1
        fam_counts = runner._lp_family_counts([])
        assert "KXRT-JUM-30" in fam_counts["KXRT-JUM"]
        assert len(fam_counts["KXRT-JUM"]) >= runner.cfg.lp_max_markets_per_family
        assert "KXPRECIPNIGHTSWEEKENDS-01DEC26-01JUN27-SEA" in fam_counts["KXPRECIP"]
        assert "KXDUST" not in fam_counts
    finally:
        asyncio.run(ex.aclose())
        sc.close()
        runner.store.close()


def test_halted_reconcile_still_clears_settled_positions(tmp_path):
    from pmbot.sbe_live import LiveRiskGuard

    pem = _pem()
    db_path = tmp_path / "halted_settle.sqlite"
    guard = LiveRiskGuard(db_path, initial_bankroll_usd=250.0, max_drawdown=0.20)
    guard.halt("drawdown: equity 199.00 < floor 200.00")

    class StubClient(KalshiClient):
        def get(self, path: str, **params):
            if path == "/portfolio/orders":
                return {"orders": []}
            if path == "/portfolio/fills":
                return {"fills": []}
            return {}

        def balance(self):
            return {"balance": 15343, "portfolio_value": 4400}

        def positions(self):
            return [{"ticker": "KXRT-JUM-35", "position_fp": "-50.0"}]

    async def run() -> None:
        sc = StubClient(DEMO, key_id="demo-k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(
            DEMO,
            key_id="demo-k",
            private_key_pem=pem,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"orders": []})),
        )
        runner = SBEDemoGateRunner(
            DemoGateConfig(db_path=str(db_path)),
            sync_client=sc,
            executor=ex,
            risk_guard=guard,
        )
        try:
            runner._halt_shutdown_done = True
            runner.net_positions["KXHIGHCHI-26DEC19-B42.5"] = -16.0
            runner.open_inventory_cost["KXHIGHCHI-26DEC19-B42.5"] = 14.40
            runner.net_positions["KXRT-JUM-35"] = -50.0
            runner.open_inventory_cost["KXRT-JUM-35"] = 9.50
            await runner._reconcile_once()
            assert runner.net_positions["KXHIGHCHI-26DEC19-B42.5"] == 0.0
            assert "KXHIGHCHI-26DEC19-B42.5" not in runner.open_inventory_cost
            assert runner.net_positions["KXRT-JUM-35"] == -50.0
            assert runner._total_open_inventory_cost() == 9.50
            assert guard.halted_reason is not None
        finally:
            await ex.aclose()
            sc.close()
            runner.store.close()
            guard.close()

    asyncio.run(run())


def test_weather_ladder_disagreement_exempts_dead_brackets_without_sensor_anomaly():
    import dataclasses
    import datetime as dt

    station = weather_anchor.STATIONS_BY_ICAO["KMIA"]
    target_date = dt.date(2026, 12, 16)
    _, end_ts = weather_anchor.climate_day_window_utc(target_date, station.lst_utc_offset_hours)
    now_ts = end_ts - 4.0 * 3600.0
    summary = weather_anchor.DailyObservationSummary(
        icao="KMIA",
        target_date=target_date,
        observed_max_f=70.0,
        observed_min_f=64.0,
        latest_temp_f=69.5,
        latest_obs_ts=now_ts - 300.0,
        obs_count=18,
        has_24h_summary=False,
        total_precip_in=0.0,
    )
    forecast_hourly = [(now_ts + 3600.0, 70.5)]
    brackets = [
        weather_anchor.WeatherBracket("KXHIGHMIA-26DEC16-B67.5", "KXHIGHMIA-26DEC16", "KXHIGHMIA", "high", "between", 67.0, 68.0, 0.01, 0.02),
        weather_anchor.WeatherBracket("KXHIGHMIA-26DEC16-B73.5", "KXHIGHMIA-26DEC16", "KXHIGHMIA", "high", "between", 73.0, 74.0, 0.03, 0.08),
        weather_anchor.WeatherBracket("KXHIGHMIA-26DEC16-B71.5", "KXHIGHMIA-26DEC16", "KXHIGHMIA", "high", "between", 71.0, 72.0, 0.88, 0.95),
    ]
    rep = weather_anchor.evaluate_weather_event(
        brackets,
        station,
        target_date,
        summary,
        now_ts=now_ts,
        forecast_hourly=forecast_hourly,
    )
    sig_dead = next(s for s in rep.signals if s.ticker.endswith("B67.5"))
    assert sig_dead.hard_bound_state == "dead"
    assert rep.ladder_gap > 0.40
    assert not rep.has_sensor_anomaly

    gated = select_weather_execution_candidates(
        [rep],
        open_max_remaining_hours=None,
        max_market_disagreement=0.12,
        max_ladder_disagreement=0.12,
    )
    assert [s.ticker for s, _, _, _ in gated] == ["KXHIGHMIA-26DEC16-B67.5"]

    anom_rep = dataclasses.replace(rep, has_sensor_anomaly=True)
    assert (
        select_weather_execution_candidates(
            [anom_rep],
            open_max_remaining_hours=None,
            max_market_disagreement=0.12,
            max_ladder_disagreement=0.12,
        )
        == []
    )


def test_lp_refresh_loop_bails_early_on_transient_503(tmp_path):
    pem = _pem()
    db_path = tmp_path / "lp_503.sqlite"
    post_calls: list[str] = []
    stop_event = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "/orders" in request.url.path:
            post_calls.append(request.url.path)
            stop_event.set()
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(200, json={"orders": []})

    class StubWS:
        connected = False

    async def run() -> None:
        sc = KalshiClient(DEMO, key_id="demo-k", private_key_pem=pem)
        ex = AsyncKalshiExecutor(DEMO, key_id="demo-k", private_key_pem=pem, transport=httpx.MockTransport(handler))
        runner = SBEDemoGateRunner(
            DemoGateConfig(db_path=str(db_path), bankroll_usd=200.0, min_free_cash_usd=10.0, lp_refresh_s=0.05),
            sync_client=sc,
            executor=ex,
        )
        try:
            runner._refresh_balances_sync = lambda: {0: 500.0}
            runner._account_positions = {}
            runner._select_demo_lip_candidates_sync = lambda: [
                (f"KXMKT-503-{i}", "no", 0.50, 4.0, 0.10 - 0.01 * i) for i in range(5)
            ]
            await runner._lp_refresh_loop(StubWS(), stop_event)
            assert len(post_calls) == 1
            assert runner._last_place_error_status == 503
            rej = runner.store.con.execute(
                "SELECT COUNT(*) FROM sbe_demo_events WHERE kind = 'order_rejected'"
            ).fetchone()[0]
            assert rej == 1
        finally:
            await ex.aclose()
            sc.close()
            runner.store.close()

    asyncio.run(run())




