from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from pmbot import sbe_demo
from test_graceful_stop import FakeExchange, _demo_runner
from test_unrecorded_positions import OnePass, events

OFFLINE = SimpleNamespace(connected=False)


def _ready_runner(tmp_path, exchange, **cfg_overrides):
    bankroll_usd = cfg_overrides.pop("bankroll_usd", 30.0)
    min_free_cash_usd = cfg_overrides.pop("min_free_cash_usd", 10.0)
    runner = _demo_runner(
        tmp_path,
        exchange,
        max_lp_quotes=cfg_overrides.pop("max_lp_quotes", 12),
        weather_max_quotes=cfg_overrides.pop("weather_max_quotes", 6),
        max_quote_usd=cfg_overrides.pop("max_quote_usd", 4.0),
        contracts_per_side=cfg_overrides.pop("contracts_per_side", 10),
        min_contracts=cfg_overrides.pop("min_contracts", 1),
        **cfg_overrides,
    )
    runner.cfg.bankroll_usd = bankroll_usd
    runner.cfg.min_free_cash_usd = min_free_cash_usd
    runner._refresh_balances_sync = lambda: {0: 500.0}
    runner._shard_balances = {0: 500.0}
    runner._account_positions = {}
    runner._fee_guard_ok = True
    runner._fee_guard_tried.set()
    return runner


def test_lp_refresh_recomputes_room_after_candidate_scan(tmp_path):
    """Weather orders placed during the ~35s LP scan shrink room before LIP places."""
    exchange = FakeExchange()
    started, release = threading.Event(), threading.Event()
    candidates = [
        (f"KXFAKE-BIG-{i}", "no", 0.50, 8.0, 0.90 - 0.01 * i) for i in range(9)
    ] + [("KXFAKE-SMALL", "no", 0.50, 4.0, 0.10)]

    def slow_scan():
        started.set()
        release.wait(10)
        return candidates

    async def scenario():
        runner = _ready_runner(tmp_path, exchange, bankroll_usd=30.0)
        try:
            runner._select_demo_lip_candidates_sync = slow_scan
            lp_task = asyncio.create_task(runner._lp_refresh_loop(OFFLINE, OnePass()))
            while not started.is_set():
                await asyncio.sleep(0.005)
            # During the candidate scan, weather uses $8.00, leaving $22.00 of the $30.00 bankroll.
            await runner._place_live_order(engine="wth", ticker="KXHIGHFAKE-1", side="yes", price=0.80, contracts=5.0)
            await runner._place_live_order(engine="wth", ticker="KXHIGHFAKE-2", side="yes", price=0.80, contracts=5.0)
            release.set()
            await lp_task
            lip_tickers = sorted(o.ticker for o in runner.live_orders.values() if o.engine == "lip")
            over = events(runner, "order_over_limit")
            return lip_tickers, over
        finally:
            runner.store.close()

    lip_tickers, over = asyncio.run(scenario())
    assert over == []
    # $22.00 room fits 5 x $4.00 + 1 x $2.00 = $22.00; the other 4 x $4.00 are skipped cleanly.
    assert lip_tickers == [f"KXFAKE-BIG-{i}" for i in range(5)] + ["KXFAKE-SMALL"]


def test_lp_refresh_prod_scan_recomputes_room_and_active_quotes(tmp_path):
    """Prod scan also recomputes live room and active_lp (and family counts) after its await."""
    exchange = FakeExchange()
    started, release = threading.Event(), threading.Event()
    candidates = [
        ("KXFAM-A2", "no", 0.50, 8.0, 0.90, 0.0),
        ("KXFAM-B1", "no", 0.50, 8.0, 0.80, 0.0),
        ("KXFAM-C1", "no", 0.50, 8.0, 0.70, 0.0),
    ]

    def slow_prod_scan(_accrual_snap):
        started.set()
        release.wait(10)
        return {}, candidates

    async def scenario():
        runner = _ready_runner(
            tmp_path,
            exchange,
            bankroll_usd=12.0,
            max_lp_quotes=2,
            lp_max_markets_per_family=1,
        )
        try:
            runner._allow_prod = True
            runner._select_prod_lip_candidates_sync = slow_prod_scan
            # Existing resting quote in family KXFAM; occupies 1 of 2 LP slots before the scan.
            first = await runner._place_live_order(engine="lip", ticker="KXFAM-A1", side="no", price=0.50, contracts=8.0)
            assert first is not None
            lp_task = asyncio.create_task(runner._lp_refresh_loop(OFFLINE, OnePass()))
            while not started.is_set():
                await asyncio.sleep(0.005)
            # During the scan: the old KXFAM quote is removed, and weather spends $8.00, leaving $4.00 room.
            runner.live_orders.pop(first.client_order_id, None)
            await runner._place_live_order(engine="wth", ticker="KXHIGHFAKE-1", side="yes", price=0.80, contracts=10.0)
            release.set()
            await lp_task
            lip_tickers = sorted(o.ticker for o in runner.live_orders.values() if o.engine == "lip")
            over = events(runner, "order_over_limit")
            return lip_tickers, over
        finally:
            runner.store.close()

    lip_tickers, over = asyncio.run(scenario())
    assert over == []
    # Refreshed active_lp freed the KXFAM family cap, and refreshed room ($4.00) fits only KXFAM-A2.
    assert lip_tickers == ["KXFAM-A2"]


def test_lp_refresh_recomputes_room_between_candidate_placements(tmp_path):
    """Room shrunk while awaiting _place_live_order for candidate 1 stops candidate 2 cleanly."""
    exchange = FakeExchange()
    candidates = [
        ("KXFAKE-M1", "no", 0.50, 8.0, 0.90),
        ("KXFAKE-M2", "no", 0.50, 8.0, 0.80),
        ("KXFAKE-M3", "no", 0.50, 8.0, 0.70),
    ]

    async def scenario():
        runner = _ready_runner(tmp_path, exchange, bankroll_usd=12.0)
        try:
            runner._select_demo_lip_candidates_sync = lambda: candidates
            injected = False

            async def shrink_room_mid_pass():
                nonlocal injected
                if not injected:
                    injected = True
                    # While M1 ($4.00) is in flight, weather takes the remaining $8.00.
                    await runner._place_live_order(
                        engine="wth", ticker="KXHIGHFAKE-MID", side="yes", price=0.80, contracts=10.0
                    )

            exchange.before_accept = shrink_room_mid_pass
            await runner._lp_refresh_loop(OFFLINE, OnePass())
            lip_tickers = sorted(o.ticker for o in runner.live_orders.values() if o.engine == "lip")
            over = events(runner, "order_over_limit")
            return lip_tickers, over
        finally:
            runner.store.close()

    lip_tickers, over = asyncio.run(scenario())
    assert over == []
    assert lip_tickers == ["KXFAKE-M1"]


def test_lp_refresh_fills_slot_freed_during_scan(tmp_path):
    """If an existing LIP quote leaves during the scan, refreshed active_lp fills up to max_lp_quotes."""
    exchange = FakeExchange()
    started, release = threading.Event(), threading.Event()
    candidates = [
        ("KXFAKE-NEW-1", "no", 0.50, 4.0, 0.90),
        ("KXFAKE-NEW-2", "no", 0.50, 4.0, 0.80),
    ]

    def slow_scan():
        started.set()
        release.wait(10)
        return candidates

    async def scenario():
        runner = _ready_runner(tmp_path, exchange, bankroll_usd=30.0, max_lp_quotes=2)
        try:
            runner._select_demo_lip_candidates_sync = slow_scan
            existing = await runner._place_live_order(engine="lip", ticker="KXFAKE-OLD", side="no", price=0.50, contracts=4.0)
            assert existing is not None
            lp_task = asyncio.create_task(runner._lp_refresh_loop(OFFLINE, OnePass()))
            while not started.is_set():
                await asyncio.sleep(0.005)
            # Existing quote cancels during the scan; both slots are now free.
            runner.live_orders.pop(existing.client_order_id, None)
            release.set()
            await lp_task
            return sorted(o.ticker for o in runner.live_orders.values() if o.engine == "lip"), events(runner, "order_over_limit")
        finally:
            runner.store.close()

    lip_tickers, over = asyncio.run(scenario())
    assert over == []
    assert lip_tickers == ["KXFAKE-NEW-1", "KXFAKE-NEW-2"]


def test_weather_loop_recomputes_room_between_candidate_placements(tmp_path, monkeypatch):
    """Room shrunk while awaiting weather order 1 skips weather order 2 without order_over_limit."""
    exchange = FakeExchange()
    found = [
        (SimpleNamespace(ticker="KXHIGHFAKE-E1-T1", event_ticker="KXHIGHFAKE-E1"), "yes", 0.80, 0.10),
        (SimpleNamespace(ticker="KXHIGHFAKE-E2-T1", event_ticker="KXHIGHFAKE-E2"), "yes", 0.80, 0.09),
        (SimpleNamespace(ticker="KXHIGHFAKE-E3-T1", event_ticker="KXHIGHFAKE-E3"), "yes", 0.80, 0.08),
    ]
    monkeypatch.setattr(sbe_demo.weather_anchor, "scan_live_weather", lambda *_a, **_k: [])
    monkeypatch.setattr(sbe_demo, "select_weather_execution_candidates", lambda *_a, **_k: found)

    async def scenario():
        runner = _ready_runner(tmp_path, exchange, bankroll_usd=12.0, max_quote_usd=4.0)
        try:
            runner._shard_balances = {0: 500.0}
            injected = False

            async def shrink_room_mid_weather():
                nonlocal injected
                if not injected:
                    injected = True
                    # While E1 ($4.00) is in flight, LP consumes the remaining $8.00.
                    await runner._place_live_order(
                        engine="lip", ticker="KXFAKE-LIP-MID", side="no", price=0.80, contracts=10.0
                    )

            exchange.before_accept = shrink_room_mid_weather
            await runner._weather_loop(OFFLINE, OnePass())
            wth_tickers = sorted(o.ticker for o in runner.live_orders.values() if o.engine == "wth")
            over = events(runner, "order_over_limit")
            return wth_tickers, over
        finally:
            runner.store.close()

    wth_tickers, over = asyncio.run(scenario())
    assert over == []
    assert wth_tickers == ["KXHIGHFAKE-E1-T1"]


def test_lp_refresh_skips_scan_when_room_below_threshold_and_respects_exact_boundary(tmp_path):
    """Fast-path skips scanning when room < $0.50; exact-boundary float noise still places cleanly."""
    exchange = FakeExchange()
    scans = 0

    def count_scan():
        nonlocal scans
        scans += 1
        return [("KXFAKE-EXACT", "no", 0.31, 10.0, 0.90)]

    async def scenario():
        runner = _ready_runner(tmp_path, exchange, bankroll_usd=10.0)
        try:
            runner._select_demo_lip_candidates_sync = count_scan
            # Use $6.90 -> remaining room is 10.0 - 6.9 = 3.0999999999999996; 0.31 * 10 = 3.10 fits within EPS.
            await runner._place_live_order(engine="wth", ticker="KXHIGHFAKE-BASE", side="yes", price=0.69, contracts=10.0)
            await runner._lp_refresh_loop(OFFLINE, OnePass())
            after_first = sorted(o.ticker for o in runner.live_orders.values() if o.engine == "lip")
            # Now room is ~$0.00 (< $0.50): second pass must not call the candidate scan at all.
            await runner._lp_refresh_loop(OFFLINE, OnePass())
            return after_first, scans, events(runner, "order_over_limit")
        finally:
            runner.store.close()

    after_first, total_scans, over = asyncio.run(scenario())
    assert over == []
    assert after_first == ["KXFAKE-EXACT"]
    assert total_scans == 1
