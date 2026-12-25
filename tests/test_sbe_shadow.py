from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest

from pmbot.engines import crypto_pricer, rfq_pricer
from pmbot.kalshi import sbe
from pmbot.kalshi.client import KalshiClient
from pmbot.lp import Program, SideQuote
from pmbot.sbe_shadow import (
    SBEShadowEngine,
    ShadowConfig,
    _rfq_passes_fast_independence,
    prune_tape_dir,
    sbe_status,
)


def test_fast_rfq_independence_catches_same_game_and_allows_cross_match():
    same_game = sbe.RfqCreatedEvent(
        sid=1,
        seq=1,
        sending_ts_ms=1000,
        request_id=0,
        rfq_id="rfq-sg",
        market_ticker="MVE-1",
        event_ticker="MVE-E1",
        mve_collection_ticker="KXMVECROSSCATEGORY-R",
        rfq_batch_id="",
        creator_id="a" * 64,
        created_ts_ns=1000,
        contracts=10.0,
        target_cost=10.0,
        allowed_leg_misses=0,
        legs=[
            sbe.RfqLeg("yes", None, "KXNBAGAME-26DEC04SASDAL", "KXNBAGAME-26DEC04SASDAL-SAS"),
            sbe.RfqLeg("yes", None, "KXNBATOTAL-26DEC04SASDAL", "KXNBATOTAL-26DEC04SASDAL-199"),
        ],
    )
    assert not _rfq_passes_fast_independence(same_game)

    independent = sbe.RfqCreatedEvent(
        sid=1,
        seq=2,
        sending_ts_ms=1000,
        request_id=0,
        rfq_id="rfq-ind",
        market_ticker="MVE-2",
        event_ticker="MVE-E2",
        mve_collection_ticker="KXMVECROSSCATEGORY-R",
        rfq_batch_id="",
        creator_id="a" * 64,
        created_ts_ns=1000,
        contracts=10.0,
        target_cost=10.0,
        allowed_leg_misses=0,
        legs=[
            sbe.RfqLeg("yes", None, "KXNBAGAME-26DEC04SASDAL", "KXNBAGAME-26DEC04SASDAL-SAS"),
            sbe.RfqLeg("yes", None, "KXLALIGAGAME-26DEC04ALAESP", "KXLALIGAGAME-26DEC04ALAESP-ALA"),
        ],
    )
    assert _rfq_passes_fast_independence(independent)


def test_sbe_shadow_counterfactual_shield_save_and_accrual(tmp_path):
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(KalshiClient(), cfg)
    ticker = "KXTEST-26DEC10-A"
    t0 = 1_796_370_000.0
    prog = Program(ticker, "KXTEST", 100.0, 100.0, 0.5, t0 - 3600, t0 + 86400)
    eng.programs[ticker] = prog
    eng.shield.set_program(prog)

    snap = sbe.OrderbookSnapshot(
        sid=1,
        seq=1,
        sending_ts_ms=int(t0 * 1000),
        request_id=0,
        clock=1,
        market_id=None,
        market_ticker=ticker,
        yes_levels=[(0.60, 100.0), (0.59, 100.0)],
        no_levels=[(0.38, 100.0), (0.37, 100.0)],
    )
    eng.books.apply_snapshot(snap)
    cid = eng.place_shadow_lp_quote(ticker, "yes", 0.60, 20.0, 100.0, 100.0, now_ts=t0)
    assert cid is not None
    eng.handle_main_event(snap, now_ts=t0)

    drain = sbe.OrderbookDelta(
        sid=1,
        seq=2,
        sending_ts_ms=int((t0 + 10.0) * 1000),
        request_id=0,
        clock=2,
        market_id="0" * 32,
        market_ticker=ticker,
        price=0.60,
        delta=-80.0,
        side="yes",
        updated_ts_ms=int((t0 + 10.0) * 1000),
    )
    eng.books.apply_delta(drain)
    eng.handle_main_event(drain, now_ts=t0 + 10.0)
    assert eng.shield_cancels["queue_drained"] == 1
    assert cid in eng.shadow_orders
    assert eng.shadow_orders[cid].ghost_eligible
    assert cid not in eng.ghost_orders  # does not spawn ghost until 50ms cancel lands

    sweep_trade = sbe.TradeEvent(
        sid=2,
        seq=1,
        sending_ts_ms=int((t0 + 11.0) * 1000),
        request_id=0,
        market_ticker=ticker,
        count=200.0,
        event_ts_ms=int((t0 + 11.0) * 1000),
        yes_price=0.58,
        taker_side="no",
        is_block_trade=False,
        trade_id="1" * 32,
    )
    eng.handle_main_event(sweep_trade, now_ts=t0 + 11.0)
    assert eng.lp_fills_count == 0
    assert eng.counterfactual_saves_count == 1

    hb = eng.flush_accruals_and_heartbeat(now_ts=t0 + 12.0)
    assert hb["lp_counterfactual_saves"] == 1
    assert hb["lp_accrued_total_usd"] > 0.0
    eng.store.close()

    status = sbe_status(tmp_path / "shadow.sqlite")
    assert status["latest_heartbeat"]["lp_counterfactual_saves"] == 1


def test_sbe_shadow_rfq_evaluation_and_cf5hz_delta_cancel(tmp_path):
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(KalshiClient(), cfg)
    t0 = time.time()
    eng.leg_cache["LEG-A"] = (
        t0,
        rfq_pricer.LegQuote("LEG-A", "EVA-26DEC04AAA", "Sports", "yes", 0.54, 0.56, 100.0, "EVA"),
    )
    eng.leg_cache["LEG-B"] = (
        t0,
        rfq_pricer.LegQuote("LEG-B", "EVB-26DEC04BBB", "Politics", "yes", 0.59, 0.61, 100.0, "EVB"),
    )
    rfq = sbe.RfqCreatedEvent(
        sid=1,
        seq=1,
        sending_ts_ms=int(t0 * 1000),
        request_id=0,
        rfq_id="rfq-live-1",
        market_ticker="MVE-COMBO-1",
        event_ticker="MVE-E",
        mve_collection_ticker="KXMVECROSSCATEGORY-R",
        rfq_batch_id="",
        creator_id="a" * 64,
        created_ts_ns=int(t0 * 1e9),
        contracts=10.0,
        target_cost=10.0,
        allowed_leg_misses=0,
        legs=[
            sbe.RfqLeg("yes", None, "EVA-26DEC04AAA", "LEG-A"),
            sbe.RfqLeg("yes", None, "EVB-26DEC04BBB", "LEG-B"),
        ],
    )
    eng.handle_main_event(rfq, now_ts=t0)
    assert eng.rfqs_independent == 1
    assert eng.rfqs_quoted == 1

    row_id = eng.store.insert_crypto_signal(
        t0, "KXBTCD-TEST", "KXBTCD-EV", "BRTI", 50000.0, 50500.0, 3600.0, 0.8, 1.5, 0.15, 0.25, 0.27, -0.11, "no", 25.0
    )
    from pmbot.sbe_shadow import _CryptoShadowOrder

    eng.crypto_orders["KXBTCD-TEST"] = _CryptoShadowOrder(
        row_id, "KXBTCD-TEST", "KXBTCD-EV", "BRTI", "no", 0.73, 50000.0, 25.0, t0, adverse_sign=1
    )
    favorable_tick = sbe.CfBenchmarks5HzEvent(
        sid=1,
        seq=1,
        sending_ts_ms=int(t0 * 1000),
        request_id=0,
        source_ts_ms=int(t0 * 1000),
        received_at_ms=int(t0 * 1000),
        value_usd=49900.0,
        index_id="BRTI",
        raw_data="{}",
    )
    eng.handle_feed_event(favorable_tick, now_ts=t0)
    assert eng.crypto_orders["KXBTCD-TEST"].cancel_effective_ts is None

    adverse_tick = sbe.CfBenchmarks5HzEvent(
        sid=1,
        seq=2,
        sending_ts_ms=int((t0 + 0.2) * 1000),
        request_id=0,
        source_ts_ms=int((t0 + 0.2) * 1000),
        received_at_ms=int((t0 + 0.2) * 1000),
        value_usd=50040.0,
        index_id="BRTI",
        raw_data="{}",
    )
    eng.handle_feed_event(adverse_tick, now_ts=t0 + 0.2)
    assert eng.crypto_orders["KXBTCD-TEST"].cancel_effective_ts is not None
    assert eng.crypto_orders["KXBTCD-TEST"].ghost_eligible
    assert row_id not in eng.crypto_ghosts

    hit_after_cancel = sbe.TradeEvent(
        sid=2,
        seq=1,
        sending_ts_ms=int((t0 + 1.0) * 1000),
        request_id=0,
        market_ticker="KXBTCD-TEST",
        count=15.0,
        event_ts_ms=int((t0 + 1.0) * 1000),
        yes_price=0.28,
        taker_side="yes",
        is_block_trade=False,
        trade_id="2" * 32,
    )
    eng.handle_main_event(hit_after_cancel, now_ts=t0 + 1.0)
    assert "KXBTCD-TEST" not in eng.crypto_orders
    assert eng.crypto_fills_count == 0
    assert eng.crypto_counterfactual_saves == 1

    eng._prune_memory_caches(t0 + 400.0)
    assert "LEG-A" not in eng.leg_cache
    eng.store.close()


def test_inflight_cancel_fill_does_not_double_count_as_ghost_and_kxrt_family_split(tmp_path):
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(KalshiClient(), cfg)
    assert eng.shield.family_of("KXRT-ZER-55") == "KXRT-ZER"
    assert eng.shield.family_of("KXRT-AVE-87") == "KXRT-AVE"
    assert eng.shield.family_of("KXHORMUZWEEKLY-26DEC06-T14") == "KXHORMUZ"
    assert eng.shield.family_of("KXHORMUZPEAK-26DEC06-T3") == "KXHORMUZ"

    ticker = "KXTEST-26DEC10-B"
    t0 = 1_796_370_000.0
    prog = Program(ticker, "KXTEST", 100.0, 100.0, 0.5, t0 - 3600, t0 + 86400)
    eng.programs[ticker] = prog
    eng.shield.set_program(prog)
    snap = sbe.OrderbookSnapshot(
        sid=1,
        seq=1,
        sending_ts_ms=int(t0 * 1000),
        request_id=0,
        clock=1,
        market_id=None,
        market_ticker=ticker,
        yes_levels=[(0.60, 100.0)],
        no_levels=[(0.38, 100.0)],
    )
    eng.books.apply_snapshot(snap)
    cid = eng.place_shadow_lp_quote(ticker, "yes", 0.60, 20.0, 100.0, 100.0, now_ts=t0)
    assert cid is not None
    drain = sbe.OrderbookDelta(
        sid=1,
        seq=2,
        sending_ts_ms=int((t0 + 5.0) * 1000),
        request_id=0,
        clock=2,
        market_id="0" * 32,
        market_ticker=ticker,
        price=0.60,
        delta=-80.0,
        side="yes",
        updated_ts_ms=int((t0 + 5.0) * 1000),
    )
    eng.books.apply_delta(drain)
    eng.handle_main_event(drain, now_ts=t0 + 5.0)

    # Trade arrives 10ms later (< 50ms cancel latency): fills real order ONLY, never counterfactual ghost.
    fast_trade = sbe.TradeEvent(
        sid=2,
        seq=1,
        sending_ts_ms=int((t0 + 5.01) * 1000),
        request_id=0,
        market_ticker=ticker,
        count=100.0,
        event_ts_ms=int((t0 + 5.01) * 1000),
        yes_price=0.58,
        taker_side="no",
        is_block_trade=False,
        trade_id="3" * 32,
    )
    eng.handle_main_event(fast_trade, now_ts=t0 + 5.01)
    assert eng.lp_fills_count == 1
    assert eng.counterfactual_saves_count == 0
    assert cid not in eng.ghost_orders
    eng.store.close()


def test_crypto_queue_ahead_blocks_partial_at_price_fills_and_fills_after_drain(tmp_path):
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(KalshiClient(), cfg)
    t0 = 1_796_370_000.0
    row_id = eng.store.insert_crypto_signal(
        t0, "KXBTCD-QTEST", "KXBTCD-EV", "BRTI", 50000.0, 50500.0, 3600.0, 0.8, 1.5, 0.15, 0.25, 0.27, -0.11, "no", 50.0
    )
    from pmbot.sbe_shadow import _CryptoShadowOrder

    eng.crypto_orders["KXBTCD-QTEST"] = _CryptoShadowOrder(
        row_id, "KXBTCD-QTEST", "KXBTCD-EV", "BRTI", "no", 0.73, 50000.0, 50.0, t0, adverse_sign=1, queue_ahead=50.0
    )
    # Trade AT our price (yes=0.27 -> no=0.73) for 40 contracts: drains queue from 50 -> 10, 0 fill.
    t1 = sbe.TradeEvent(
        sid=2, seq=1, sending_ts_ms=int((t0 + 1.0) * 1000), request_id=0,
        market_ticker="KXBTCD-QTEST", count=40.0, event_ts_ms=int((t0 + 1.0) * 1000),
        yes_price=0.27, taker_side="yes", is_block_trade=False, trade_id="a" * 32,
    )
    eng.handle_main_event(t1, now_ts=t0 + 1.0)
    assert eng.crypto_fills_count == 0
    assert eng.crypto_orders["KXBTCD-QTEST"].queue_ahead == 10.0

    # Next trade AT our price for 15 contracts: clears last 10 queue, fills 5 of our 10 contracts.
    t2 = sbe.TradeEvent(
        sid=2, seq=2, sending_ts_ms=int((t0 + 2.0) * 1000), request_id=0,
        market_ticker="KXBTCD-QTEST", count=15.0, event_ts_ms=int((t0 + 2.0) * 1000),
        yes_price=0.27, taker_side="yes", is_block_trade=False, trade_id="b" * 32,
    )
    eng.handle_main_event(t2, now_ts=t0 + 2.0)
    assert eng.crypto_fills_count == 1
    assert eng.crypto_orders["KXBTCD-QTEST"].remaining == 5.0
    eng.store.close()


def test_prune_tape_dir_enforces_quota(tmp_path):
    for i in range(4):
        p = tmp_path / f"chunk_{i}.jsonl.gz"
        p.write_bytes(b"x" * 100)
    removed = prune_tape_dir(tmp_path, max_bytes=250)
    assert removed == 2
    assert len(list(tmp_path.glob("*.jsonl.gz"))) == 2


def test_ws_consumers_retry_initial_connect_and_resubscribe_active_orders(tmp_path, capsys):
    import asyncio
    import json
    import socket
    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close
    from pmbot.kalshi.ws import KalshiSBEStream

    class FakeWS:
        def __init__(self, frames, on_recv_done=None):
            self._frames = list(frames)
            self._on_recv_done = on_recv_done
            self.subprotocol = sbe.SUBPROTOCOL
            self.sent = []
            self.closed = False

        async def send(self, data):
            self.sent.append(json.loads(data))

        async def recv(self):
            if not self._frames:
                if self._on_recv_done:
                    self._on_recv_done()
                raise ConnectionClosedOK(Close(1000, "done"), None)
            return self._frames.pop(0)

        async def close(self):
            self.closed = True

    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(KalshiClient(), cfg)
    t0 = 1_796_370_000.0
    prog = Program("KXTEST-LP", "KXTEST", 100.0, 100.0, 0.5, t0 - 3600, t0 + 86400)
    eng.programs["KXTEST-LP"] = prog
    eng.shield.set_program(prog)
    eng.place_shadow_lp_quote("KXTEST-LP", "yes", 0.55, 20.0, 100.0, 100.0, now_ts=t0)
    from pmbot.sbe_shadow import _CryptoShadowOrder

    row_id = eng.store.insert_crypto_signal(
        t0, "KXBTCD-RETRY", "KXBTCD-EV", "BRTI", 50000.0, 50500.0, 3600.0, 0.8, 1.5, 0.15, 0.25, 0.27, -0.11, "no", 50.0
    )
    eng.crypto_orders["KXBTCD-RETRY"] = _CryptoShadowOrder(
        row_id, "KXBTCD-RETRY", "KXBTCD-EV", "BRTI", "no", 0.73, 50000.0, 50.0, t0, adverse_sign=1, queue_ahead=10.0
    )

    main_stop = asyncio.Event()
    main_attempts = 0
    main_sockets: list[FakeWS] = []

    async def main_connect(*args, **kwargs):
        nonlocal main_attempts
        main_attempts += 1
        if main_attempts == 1:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        ws = FakeWS(
            [json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "communications", "sid": 1}})],
            on_recv_done=main_stop.set,
        )
        main_sockets.append(ws)
        return ws

    feeds_stop = asyncio.Event()
    feeds_attempts = 0
    feeds_sockets: list[FakeWS] = []

    async def feeds_connect(*args, **kwargs):
        nonlocal feeds_attempts
        feeds_attempts += 1
        if feeds_attempts == 1:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        ws = FakeWS(
            [json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "cfbenchmarks_value_5hz", "sid": 2}})],
            on_recv_done=feeds_stop.set,
        )
        feeds_sockets.append(ws)
        return ws

    async def scenario():
        main_ws = KalshiSBEStream(
            eng.client, env="prod", endpoint="external-api-ws", auto_reconnect=False, connect_fn=main_connect
        )
        feeds_ws = KalshiSBEStream(
            eng.client, env="prod", endpoint="external-feeds", auto_reconnect=False, connect_fn=feeds_connect
        )
        await asyncio.gather(
            eng._run_main_stream(main_ws, main_stop, retry_base_s=0.001, retry_max_s=0.005),
            eng._run_feeds_stream(feeds_ws, feeds_stop, retry_base_s=0.001, retry_max_s=0.005),
        )

    asyncio.run(scenario())
    eng.store.close()

    assert main_attempts == 2
    assert feeds_attempts == 2
    assert len(main_sockets) == 1
    assert len(feeds_sockets) == 1
    main_cmds = [(m["cmd"], m["params"]) for m in main_sockets[0].sent]
    assert ("subscribe", {"channels": ["communications"]}) in main_cmds
    assert ("subscribe", {"channels": ["orderbook_delta", "trade"], "market_tickers": ["KXTEST-LP"]}) in main_cmds
    assert ("subscribe", {"channels": ["trade"], "market_tickers": ["KXBTCD-RETRY"]}) in main_cmds
    assert eng._subscribed_tickers == {"KXTEST-LP"}
    assert eng._subscribed_crypto_trades == {"KXBTCD-RETRY"}
    assert feeds_sockets[0].sent[0]["params"] == {
        "channels": ["cfbenchmarks_value_5hz"],
        "index_ids": ["BRTI", "ETHUSD_RTI", "SOLUSD_RTI"],
    }
    captured = capsys.readouterr().out
    assert '"sbe_shadow_err": "main_ws"' in captured
    assert '"sbe_shadow_err": "feeds_ws"' in captured


class _FakeMarketsClient:
    def __init__(self, markets: list[dict], series: list[dict] | None = None):
        self._markets = markets
        self._series = series or []
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, auth: bool = False, **params):
        self.calls.append((path, params))
        if path == "/markets":
            wanted = set((params.get("tickers") or "").split(","))
            return {"markets": [m for m in self._markets if not wanted or m["ticker"] in wanted]}
        if path == "/series":
            return {"series": list(self._series)}
        raise KeyError(path)

    def series_list(self, **params):
        return self.get("/series", **params)["series"]


def _make_rfq(rfq_id: str, market_ticker: str, legs: list[sbe.RfqLeg], ts: float) -> sbe.RfqCreatedEvent:
    return sbe.RfqCreatedEvent(
        sid=1,
        seq=1,
        sending_ts_ms=int(ts * 1000),
        request_id=0,
        rfq_id=rfq_id,
        market_ticker=market_ticker,
        event_ticker=f"EV-{market_ticker}",
        mve_collection_ticker="KXMVECROSSCATEGORY-R",
        rfq_batch_id="",
        creator_id="a" * 64,
        created_ts_ns=int(ts * 1e9),
        contracts=5.0,
        target_cost=5.0,
        allowed_leg_misses=0,
        legs=legs,
    )


def test_fetch_leg_quotes_real_depth_without_floor_or_default_rejects_thin_legs(tmp_path):
    fake = _FakeMarketsClient(
        markets=[
            {
                "ticker": "LEG-MISSING",
                "event_ticker": "EVMISS-26DEC17",
                "category": "Economics",
                "yes_bid_dollars": "0.5200",
                "yes_ask_dollars": "0.5400",
                "yes_bid_size_fp": None,
                "yes_ask_size_fp": None,
            },
            {
                "ticker": "LEG-THIN",
                "event_ticker": "EVTHIN-26DEC17",
                "category": "Economics",
                "yes_bid_dollars": "0.5200",
                "yes_ask_dollars": "0.5400",
                "yes_bid_size_fp": "4.00",
                "yes_ask_size_fp": "80.00",
            },
            {
                "ticker": "LEG-DEEP",
                "event_ticker": "EVDEEP-26DEC17",
                "category": "Climate",
                "yes_bid_dollars": "0.6000",
                "yes_ask_dollars": "0.6200",
                "yes_bid_size_fp": "120.00",
                "yes_ask_size_fp": "150.00",
            },
        ]
    )
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(fake, cfg)  # type: ignore[arg-type]
    rows = {lq.market_ticker: lq for lq in eng._fetch_leg_quotes(["LEG-MISSING", "LEG-THIN", "LEG-DEEP"])}
    assert rows["LEG-MISSING"].depth == 0.0
    assert rows["LEG-THIN"].depth == 4.0
    assert rows["LEG-DEEP"].depth == 120.0

    t0 = 1_796_400_000.0
    for lq in rows.values():
        eng.leg_cache[lq.market_ticker] = (t0, lq)

    rfq_missing = _make_rfq(
        "rfq-missing-size",
        "MVE-MISS",
        [sbe.RfqLeg("yes", None, "EVMISS-26DEC17", "LEG-MISSING"), sbe.RfqLeg("yes", None, "EVDEEP-26DEC17", "LEG-DEEP")],
        t0,
    )
    rfq_thin = _make_rfq(
        "rfq-thin-size",
        "MVE-THIN",
        [sbe.RfqLeg("yes", None, "EVTHIN-26DEC17", "LEG-THIN"), sbe.RfqLeg("yes", None, "EVDEEP-26DEC17", "LEG-DEEP")],
        t0 + 3.0,
    )
    eng.handle_main_event(rfq_missing, now_ts=t0)
    eng.handle_main_event(rfq_thin, now_ts=t0 + 3.0)
    assert eng.rfqs_quoted == 0

    stored = {
        r["rfq_id"]: (r["should_quote"], r["reject_reasons"])
        for r in eng.store.con.execute("SELECT rfq_id, should_quote, reject_reasons FROM sbe_rfq_signals").fetchall()
    }
    assert stored["rfq-missing-size"][0] == 0
    assert "insufficient_leg_depth" in stored["rfq-missing-size"][1]
    assert stored["rfq-thin-size"][0] == 0
    assert "insufficient_leg_depth" in stored["rfq-thin-size"][1]
    eng.store.close()


def test_shadow_depth_drop_window_10min_and_legs_json_telemetry(tmp_path):
    import json

    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(KalshiClient(), cfg)
    t0 = 1_796_400_000.0

    def snap(ticker: str, ev: str, cat: str, depth: float, ts: float, yb: float = 0.52, ya: float = 0.54) -> None:
        eng._record_leg_snapshot(
            rfq_pricer.LegQuote(ticker, ev, cat, "yes", yb, ya, depth, ev.split("-", 1)[0]),
            ts,
        )

    # Warmup (<3 earlier samples) should NOT trigger leg_book_emptied
    snap("LEG-ECON", "KXFED-26DEC", "Economics", 300.0, t0, 0.30, 0.32)
    snap("LEG-WARM", "KXNFLGAME-26DEC17SFLAC", "Sports", 1000.0, t0)
    snap("LEG-WARM", "KXNFLGAME-26DEC17SFLAC", "Sports", 1000.0, t0 + 20.0)
    snap("LEG-WARM", "KXNFLGAME-26DEC17SFLAC", "Sports", 50.0, t0 + 40.0)
    rfq_warm = _make_rfq(
        "rfq-warm",
        "MVE-WARM",
        [
            sbe.RfqLeg("yes", None, "KXNFLGAME-26DEC17SFLAC", "LEG-WARM"),
            sbe.RfqLeg("no", None, "KXFED-26DEC", "LEG-ECON"),
        ],
        t0 + 42.0,
    )
    eng.handle_main_event(rfq_warm, now_ts=t0 + 42.0)
    assert eng.rfqs_quoted == 1

    # With 3 earlier snapshots of 1000.0, a drop to 50.0 (5% < 25%) rejects with leg_book_emptied
    snap("LEG-NFL", "KXNFLGAME-26DEC19NYGBUF", "Sports", 1000.0, t0)
    snap("LEG-NFL", "KXNFLGAME-26DEC19NYGBUF", "Sports", 1000.0, t0 + 20.0)
    snap("LEG-NFL", "KXNFLGAME-26DEC19NYGBUF", "Sports", 1000.0, t0 + 40.0)
    snap("LEG-NFL", "KXNFLGAME-26DEC19NYGBUF", "Sports", 50.0, t0 + 60.0)
    rfq_drop = _make_rfq(
        "rfq-drop",
        "MVE-DROP",
        [
            sbe.RfqLeg("yes", None, "KXNFLGAME-26DEC19NYGBUF", "LEG-NFL"),
            sbe.RfqLeg("no", None, "KXFED-26DEC", "LEG-ECON"),
        ],
        t0 + 62.5,
    )
    eng.handle_main_event(rfq_drop, now_ts=t0 + 62.5)
    assert eng.rfqs_quoted == 1  # unchanged

    row_drop = eng.store.con.execute(
        "SELECT should_quote, reject_reasons, legs_json FROM sbe_rfq_signals WHERE rfq_id='rfq-drop'"
    ).fetchone()
    assert row_drop is not None
    assert row_drop["should_quote"] == 0
    assert "leg_book_emptied" in json.loads(row_drop["reject_reasons"])
    legs_data = json.loads(row_drop["legs_json"])
    assert len(legs_data) == 2
    assert legs_data[0]["side"] == "yes"
    assert legs_data[0]["event"] == "KXNFLGAME-26DEC19NYGBUF"
    assert legs_data[0]["market"] == "LEG-NFL"
    assert legs_data[0]["bid"] == 0.52
    assert legs_data[0]["ask"] == 0.54
    assert legs_data[0]["depth"] == 50.0
    assert legs_data[0]["trailing_median"] == 1000.0
    assert legs_data[0]["snapshot_age_s"] == 2.5
    # NO leg converts yes_bid=0.30, yes_ask=0.32 -> bid=0.68, ask=0.70
    assert legs_data[1]["side"] == "no"
    assert legs_data[1]["bid"] == 0.68
    assert legs_data[1]["ask"] == 0.70
    assert legs_data[1]["depth"] == 300.0
    assert legs_data[1]["trailing_median"] is None
    assert legs_data[1]["snapshot_age_s"] == 62.5

    # Recovery to 60% of median (600.0) passes
    snap("LEG-NFL", "KXNFLGAME-26DEC19NYGBUF", "Sports", 600.0, t0 + 80.0)
    rfq_recover = _make_rfq(
        "rfq-recover",
        "MVE-RECOVER",
        [
            sbe.RfqLeg("yes", None, "KXNFLGAME-26DEC19NYGBUF", "LEG-NFL"),
            sbe.RfqLeg("no", None, "KXFED-26DEC", "LEG-ECON"),
        ],
        t0 + 82.0,
    )
    eng.handle_main_event(rfq_recover, now_ts=t0 + 82.0)
    assert eng.rfqs_quoted == 2

    # After 10-minute window expires (>600s), old snapshots are evicted so <3 samples remain
    snap("LEG-ECON", "KXFED-26DEC", "Economics", 300.0, t0 + 700.0, 0.30, 0.32)
    snap("LEG-NFL", "KXNFLGAME-26DEC19NYGBUF", "Sports", 50.0, t0 + 700.0)
    assert eng.leg_cache["LEG-NFL"][1].trailing_median_depth is None
    eng.store.close()


def test_shadow_sports_leg_15s_freshness_and_series_category_fallback(tmp_path):
    fake = _FakeMarketsClient(
        markets=[
            {
                "ticker": "KXNFLGAME-26DEC17SFLAC-SF",
                "event_ticker": "KXNFLGAME-26DEC17SFLAC",
                "category": None,
                "series_ticker": None,
                "yes_bid_dollars": "0.5200",
                "yes_ask_dollars": "0.5400",
                "yes_bid_size_fp": "500.00",
                "yes_ask_size_fp": "500.00",
            },
            {
                "ticker": "KXFED-26DEC-T425",
                "event_ticker": "KXFED-26DEC",
                "category": None,
                "series_ticker": None,
                "yes_bid_dollars": "0.6000",
                "yes_ask_dollars": "0.6200",
                "yes_bid_size_fp": "400.00",
                "yes_ask_size_fp": "400.00",
            },
            {
                "ticker": "KXHIGHNY-26DEC17-B45",
                "event_ticker": "KXHIGHNY-26DEC17",
                "category": None,
                "series_ticker": None,
                "yes_bid_dollars": "0.5500",
                "yes_ask_dollars": "0.5700",
                "yes_bid_size_fp": "300.00",
                "yes_ask_size_fp": "300.00",
            },
        ],
        series=[
            {"ticker": "KXNFLGAME", "category": "Sports"},
            {"ticker": "KXFED", "category": "Economics"},
            {"ticker": "KXHIGHNY", "category": "Climate and Weather"},
        ],
    )
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
    )
    eng = SBEShadowEngine(fake, cfg)  # type: ignore[arg-type]
    rows = {
        lq.market_ticker: lq
        for lq in eng._fetch_leg_quotes(["KXNFLGAME-26DEC17SFLAC-SF", "KXFED-26DEC-T425", "KXHIGHNY-26DEC17-B45"])
    }
    assert rows["KXNFLGAME-26DEC17SFLAC-SF"].category == "Sports"
    assert rows["KXFED-26DEC-T425"].category == "Economics"

    t0 = 1_796_400_000.0
    for lq in rows.values():
        eng._record_leg_snapshot(lq, t0)

    # At +10s: Sports leg is <= 15s, evaluates and quotes
    rfq_fresh = _make_rfq(
        "rfq-sports-fresh",
        "MVE-SF-1",
        [
            sbe.RfqLeg("yes", None, "KXNFLGAME-26DEC17SFLAC", "KXNFLGAME-26DEC17SFLAC-SF"),
            sbe.RfqLeg("yes", None, "KXFED-26DEC", "KXFED-26DEC-T425"),
        ],
        t0 + 10.0,
    )
    eng.handle_main_event(rfq_fresh, now_ts=t0 + 10.0)
    assert eng.rfqs_quoted == 1

    # At +16s: Sports leg (>15s) counts as missing, skipped & re-queued; Econ leg (<=120s) is NOT re-queued
    rfq_stale = _make_rfq(
        "rfq-sports-stale",
        "MVE-SF-2",
        [
            sbe.RfqLeg("yes", None, "KXNFLGAME-26DEC17SFLAC", "KXNFLGAME-26DEC17SFLAC-SF"),
            sbe.RfqLeg("yes", None, "KXFED-26DEC", "KXFED-26DEC-T425"),
        ],
        t0 + 16.0,
    )
    eng.handle_main_event(rfq_stale, now_ts=t0 + 16.0)
    assert eng.rfqs_quoted == 1
    assert "KXNFLGAME-26DEC17SFLAC-SF" in eng._queued_leg_tickers
    assert "KXFED-26DEC-T425" not in eng._queued_leg_tickers

    # At +30s: Non-sports legs (Econ + Climate) are still fresh (<=120s), evaluates and quotes
    rfq_nonsports = _make_rfq(
        "rfq-nonsports",
        "MVE-ECON-WX",
        [
            sbe.RfqLeg("yes", None, "KXFED-26DEC", "KXFED-26DEC-T425"),
            sbe.RfqLeg("yes", None, "KXHIGHNY-26DEC17", "KXHIGHNY-26DEC17-B45"),
        ],
        t0 + 30.0,
    )
    eng.handle_main_event(rfq_nonsports, now_ts=t0 + 30.0)
    assert eng.rfqs_quoted == 2
    eng.store.close()


def test_shadow_leg_fetcher_coalesces_batches_and_records_repeat_emptied_combo(tmp_path):
    import asyncio
    import json

    fake = _FakeMarketsClient(
        markets=[
            {
                "ticker": "LEG-A",
                "event_ticker": "KXNFLGAME-26DEC17SFLAC",
                "category": "Sports",
                "yes_bid_dollars": "0.5200",
                "yes_ask_dollars": "0.5400",
                "yes_bid_size_fp": "800.00",
                "yes_ask_size_fp": "800.00",
            },
            {
                "ticker": "LEG-B",
                "event_ticker": "KXFED-26DEC",
                "category": "Economics",
                "yes_bid_dollars": "0.6000",
                "yes_ask_dollars": "0.6200",
                "yes_bid_size_fp": "400.00",
                "yes_ask_size_fp": "400.00",
            },
        ]
    )
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
        leg_fetch_coalesce_s=0.02,
        leg_fetch_min_interval_s=0.0,
    )
    eng = SBEShadowEngine(fake, cfg)  # type: ignore[arg-type]

    async def run_coalesce():
        stop = asyncio.Event()
        task = asyncio.create_task(eng._leg_fetcher_loop(stop))
        eng._queued_leg_tickers.add("LEG-A")
        eng._leg_fetch_queue.put_nowait("LEG-A")
        await asyncio.sleep(0.005)
        eng._queued_leg_tickers.add("LEG-B")
        eng._leg_fetch_queue.put_nowait("LEG-B")
        while "LEG-A" not in eng.leg_cache or "LEG-B" not in eng.leg_cache:
            await asyncio.sleep(0.005)
        stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_coalesce())
    market_calls = [c for c in fake.calls if c[0] == "/markets"]
    assert len(market_calls) == 1
    assert set(market_calls[0][1]["tickers"].split(",")) == {"LEG-A", "LEG-B"}
    assert "LEG-A" in eng.leg_depth_history and "LEG-B" in eng.leg_depth_history

    # Record initial healthy combo, then drop LEG-A after 3 earlier samples and verify same combo logs leg_book_emptied
    t0 = 1_796_400_000.0
    eng.leg_depth_history.clear()
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-A", "KXNFLGAME-26DEC17SFLAC", "Sports", "yes", 0.52, 0.54, 800.0, "KXNFLGAME"), t0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-B", "KXFED-26DEC", "Economics", "yes", 0.60, 0.62, 400.0, "KXFED"), t0)
    eng.handle_main_event(
        _make_rfq(
            "rfq-pre-review",
            "MVE-SAME-COMBO",
            [sbe.RfqLeg("yes", None, "KXNFLGAME-26DEC17SFLAC", "LEG-A"), sbe.RfqLeg("yes", None, "KXFED-26DEC", "LEG-B")],
            t0 + 1.0,
        ),
        now_ts=t0 + 1.0,
    )
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-A", "KXNFLGAME-26DEC17SFLAC", "Sports", "yes", 0.52, 0.54, 800.0, "KXNFLGAME"), t0 + 20.0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-A", "KXNFLGAME-26DEC17SFLAC", "Sports", "yes", 0.52, 0.54, 800.0, "KXNFLGAME"), t0 + 40.0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-A", "KXNFLGAME-26DEC17SFLAC", "Sports", "yes", 0.52, 0.54, 40.0, "KXNFLGAME"), t0 + 60.0)
    eng.handle_main_event(
        _make_rfq(
            "rfq-during-review",
            "MVE-SAME-COMBO",
            [sbe.RfqLeg("yes", None, "KXNFLGAME-26DEC17SFLAC", "LEG-A"), sbe.RfqLeg("yes", None, "KXFED-26DEC", "LEG-B")],
            t0 + 61.0,
        ),
        now_ts=t0 + 61.0,
    )
    assert eng.rfqs_book_emptied == 1
    rows = {
        r["rfq_id"]: json.loads(r["reject_reasons"])
        for r in eng.store.con.execute("SELECT rfq_id, reject_reasons FROM sbe_rfq_signals").fetchall()
    }
    assert "rfq-pre-review" in rows
    assert "rfq-during-review" in rows
    assert "leg_book_emptied" in rows["rfq-during-review"]

    # Pruning past the 600s window evicts stale depth history
    eng._prune_memory_caches(t0 + 700.0)
    assert "LEG-A" not in eng.leg_depth_history
    assert "LEG-B" not in eng.leg_depth_history
    eng.store.close()


def test_shadow_rfq_outcome_worker_records_traded_and_ambiguous(tmp_path):
    import asyncio
    from pmbot.kalshi.client import KalshiError

    class _TradesFakeClient:
        def __init__(self, responses):
            self._responses = responses
            self.calls = []

        def trades(self, ticker: str = "", min_ts: int | None = None, max_ts: int | None = None, **params):
            self.calls.append((ticker, min_ts, max_ts))
            resp = self._responses.pop(0)
            if isinstance(resp, Exception):
                raise resp
            return iter(resp)

    t0 = 1797412000.0
    fake = _TradesFakeClient(
        [
            KalshiError(429, "rate limited", "/markets/trades"),
            [
                {
                    "created_time": "2026-12-16T09:06:41.000000Z",
                    "count_fp": "10.00",
                    "taker_outcome_side": "yes",
                    "yes_price_dollars": "0.3500",
                    "no_price_dollars": "0.6500",
                }
            ],
        ]
    )
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
        rfq_outcome_delay_s=5.0,
        rfq_outcome_min_interval_s=0.0,
    )
    eng = SBEShadowEngine(fake, cfg)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-A", "EVA-26DEC16AAA", "Sports", "yes", 0.54, 0.56, 200.0, "EVA"), t0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-B", "EVB-26DEC16BBB", "Politics", "yes", 0.59, 0.61, 200.0, "EVB"), t0)

    rfq1 = _make_rfq(
        "rfq-out-1",
        "MVE-OUT-1",
        [sbe.RfqLeg("yes", None, "EVA-26DEC16AAA", "LEG-A"), sbe.RfqLeg("yes", None, "EVB-26DEC16BBB", "LEG-B")],
        t0,
    )
    eng.handle_main_event(rfq1, now_ts=t0)
    assert "rfq-out-1" in eng._pending_rfq_outcomes

    del1 = sbe.RfqDeletedEvent(
        sid=1,
        seq=2,
        sending_ts_ms=int((t0 + 2.0) * 1000),
        request_id=0,
        rfq_id="rfq-out-1",
        market_ticker="MVE-OUT-1",
        event_ticker="EV-MVE-OUT-1",
        rfq_batch_id="",
        creator_id="a" * 64,
        deleted_ts_ns=int((t0 + 2.0) * 1e9),
        contracts=5.0,
        target_cost=5.0,
    )
    eng.handle_main_event(del1, now_ts=t0 + 2.0)
    pending = eng._pending_rfq_outcomes["rfq-out-1"]
    assert pending.deleted_ts == t0 + 2.0
    assert pending.due_ts == t0 + 7.0

    pending.attempts = 1
    out_429, limited = asyncio.run(eng._resolve_pending_rfq_outcome(pending, now_ts=t0 + 7.0))
    assert out_429 is None
    assert limited is True

    pending.attempts = 2
    out_ok, limited2 = asyncio.run(eng._resolve_pending_rfq_outcome(pending, now_ts=t0 + 9.0))
    assert out_ok is not None
    assert limited2 is False
    assert out_ok.status == "traded"
    assert out_ok.maker_price == 0.65

    row = eng.store.con.execute("SELECT * FROM sbe_rfq_outcomes WHERE rfq_id='rfq-out-1'").fetchone()
    assert row is not None
    assert row["status"] == "traded"
    assert row["trade_count"] == 1
    assert row["taker_outcome_side"] == "yes"
    assert row["maker_price"] == 0.65

    eng._pending_rfq_outcomes.clear()
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-A", "EVA-26DEC16AAA", "Sports", "yes", 0.54, 0.56, 200.0, "EVA"), t0 + 20.0)
    rfq2 = _make_rfq(
        "rfq-out-2",
        "MVE-OUT-2",
        [sbe.RfqLeg("yes", None, "EVA-26DEC16AAA", "LEG-A"), sbe.RfqLeg("yes", None, "EVB-26DEC16BBB", "LEG-B")],
        t0 + 20.0,
    )
    rfq3 = _make_rfq(
        "rfq-out-3",
        "MVE-OUT-2",
        [sbe.RfqLeg("yes", None, "EVA-26DEC16AAA", "LEG-A"), sbe.RfqLeg("yes", None, "EVB-26DEC16BBB", "LEG-B")],
        t0 + 22.0,
    )
    eng.handle_main_event(rfq2, now_ts=t0 + 20.0)
    eng._recorded_rfq_combos.clear()
    eng.handle_main_event(rfq3, now_ts=t0 + 22.0)
    p2 = eng._pending_rfq_outcomes["rfq-out-2"]
    out_amb, _ = asyncio.run(eng._resolve_pending_rfq_outcome(p2, now_ts=t0 + 150.0))
    assert out_amb is not None
    assert out_amb.status == "ambiguous"
    assert len(fake.calls) == 2
    eng.store.close()


def test_shadow_rfq_game_exposure_cap_and_settlement_release(tmp_path):
    import asyncio
    import json

    class _ShadowFakeClient:
        def __init__(self, trade_responses, market_status):
            self._trades = list(trade_responses)
            self._market_status = dict(market_status)

        def trades(self, ticker: str = "", min_ts: int | None = None, max_ts: int | None = None, **params):
            return iter(self._trades.pop(0))

        def get(self, path: str, **params):
            if path == "/markets":
                tickers = str(params.get("tickers") or "").split(",")
                return {
                    "markets": [
                        {
                            "ticker": t,
                            "status": self._market_status.get(t, "active"),
                            "result": "yes" if self._market_status.get(t) == "settled" else "",
                        }
                        for t in tickers
                        if t
                    ]
                }
            return {}

    t0 = 1797600000.0
    fake = _ShadowFakeClient(
        trade_responses=[
            [],
            [
                {
                    "created_time": "2026-12-18T13:20:05.000000Z",
                    "count_fp": "5.00",
                    "taker_outcome_side": "yes",
                    "yes_price_dollars": "0.4500",
                    "no_price_dollars": "0.5500",
                }
            ],
        ],
        market_status={},
    )
    cfg = ShadowConfig(
        db_path=str(tmp_path / "shadow.sqlite"),
        tape_dir=str(tmp_path / "tape"),
        record_tape=False,
        rfq_outcome_delay_s=5.0,
        rfq_outcome_min_interval_s=0.0,
        rfq=rfq_pricer.RfqPricerConfig(
            bankroll_usd=500.0,
            max_notional_per_rfq_usd=25.0,
            max_bankroll_pct_per_rfq=0.05,
            max_bankroll_pct_per_game=0.01,
            require_distinct_series=True,
        ),
    )
    eng = SBEShadowEngine(fake, cfg)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("IND-SPREAD", "KXNCAAFSPREAD-26DEC18INDBYU", "Sports", "yes", 0.50, 0.52, 500.0, "KXNCAAFSPREAD"), t0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("IND-TOTAL", "KXNCAAFTOTAL-26DEC18INDBYU", "Sports", "yes", 0.50, 0.52, 500.0, "KXNCAAFTOTAL"), t0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("ALA-SPREAD", "KXNCAAFSPREAD-26DEC18CINALA", "Sports", "yes", 0.50, 0.52, 500.0, "KXNCAAFSPREAD"), t0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("FED-LEG", "KXFED-26DEC", "Economics", "yes", 0.70, 0.72, 500.0, "KXFED"), t0)

    def _rfq(rid: str, mkt: str, legs: list[sbe.RfqLeg], ts_val: float, qty: float = 5.0) -> sbe.RfqCreatedEvent:
        ev = _make_rfq(rid, mkt, legs, ts_val)
        return sbe.RfqCreatedEvent(
            sid=ev.sid,
            seq=ev.seq,
            sending_ts_ms=ev.sending_ts_ms,
            request_id=ev.request_id,
            rfq_id=ev.rfq_id,
            market_ticker=ev.market_ticker,
            event_ticker=ev.event_ticker,
            mve_collection_ticker=ev.mve_collection_ticker,
            rfq_batch_id=ev.rfq_batch_id,
            creator_id=ev.creator_id,
            contracts=qty,
            target_cost=None,
            created_ts_ns=ev.created_ts_ns,
            allowed_leg_misses=0,
            legs=legs,
        )

    r1 = _rfq("rfq-1", "MVE-1", [sbe.RfqLeg("yes", None, "KXNCAAFSPREAD-26DEC18INDBYU", "IND-SPREAD"), sbe.RfqLeg("yes", None, "KXFED-26DEC", "FED-LEG")], t0)
    eng.handle_main_event(r1, now_ts=t0)
    assert eng.game_exposure.exposure_for("26DEC18INDBYU") > 2.5
    assert eng.game_exposure.open_count == 1

    r2 = _rfq("rfq-2", "MVE-2", [sbe.RfqLeg("yes", None, "KXNCAAFTOTAL-26DEC18INDBYU", "IND-TOTAL"), sbe.RfqLeg("yes", None, "KXFED-26DEC", "FED-LEG")], t0 + 3.0)
    eng.handle_main_event(r2, now_ts=t0 + 3.0)
    assert eng.rfqs_game_capped == 1
    row2 = eng.store.con.execute("SELECT should_quote, reject_reasons, legs_json FROM sbe_rfq_signals WHERE rfq_id='rfq-2'").fetchone()
    assert row2["should_quote"] == 0
    assert "game_exposure_cap" in json.loads(row2["reject_reasons"])
    legs2 = json.loads(row2["legs_json"])
    assert legs2[0]["game_key"] == "26DEC18INDBYU"
    assert legs2[0]["game_exposure_usd"] > 2.5

    r_other = _rfq("rfq-other", "MVE-OTHER", [sbe.RfqLeg("yes", None, "KXNCAAFSPREAD-26DEC18CINALA", "ALA-SPREAD"), sbe.RfqLeg("yes", None, "KXFED-26DEC", "FED-LEG")], t0 + 6.0)
    eng.handle_main_event(r_other, now_ts=t0 + 6.0)
    assert eng.game_exposure.exposure_for("26DEC18CINALA") > 2.5

    p1 = eng._pending_rfq_outcomes.pop("rfq-1")
    out1, _ = asyncio.run(eng._resolve_pending_rfq_outcome(p1, now_ts=t0 + 10.0))
    assert out1 is not None and out1.status == "no_trade"
    assert eng.game_exposure.exposure_for("26DEC18INDBYU") == 0.0

    r3 = _rfq("rfq-3", "MVE-3", [sbe.RfqLeg("yes", None, "KXNCAAFTOTAL-26DEC18INDBYU", "IND-TOTAL"), sbe.RfqLeg("yes", None, "KXFED-26DEC", "FED-LEG")], t0 + 12.0)
    eng.handle_main_event(r3, now_ts=t0 + 12.0)
    assert eng.game_exposure.exposure_for("26DEC18INDBYU") > 2.5
    p3 = eng._pending_rfq_outcomes.pop("rfq-3")
    p3.ts = 1797600000.0
    p3.deleted_ts = 1797600006.0
    out3, _ = asyncio.run(eng._resolve_pending_rfq_outcome(p3, now_ts=t0 + 15.0))
    assert out3 is not None and out3.would_win == rfq_pricer.RFQ_OUTCOME_WIN
    assert eng.game_exposure.held_count == 1
    assert eng.game_exposure.exposure_for("26DEC18INDBYU") > 2.5

    fake._market_status["IND-TOTAL"] = "settled"
    assert eng._check_held_game_settlements_sync() == 1
    assert eng.game_exposure.exposure_for("26DEC18INDBYU") == 0.0
    assert eng.game_exposure.held_count == 0
    eng.store.close()


def test_shadow_store_migrates_and_records_weather_ladder_gap(tmp_path):
    import datetime as dt
    import sqlite3
    from pmbot.engines import weather_anchor
    from pmbot.sbe_shadow import ShadowStore

    db_path = tmp_path / "legacy_shadow.sqlite"
    con = sqlite3.connect(db_path)
    con.execute(
        """CREATE TABLE sbe_weather_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            ticker TEXT NOT NULL,
            event_ticker TEXT NOT NULL,
            icao TEXT NOT NULL,
            target_date TEXT NOT NULL,
            observed_max_f REAL,
            forecast_rem_max_f REAL,
            hard_state TEXT NOT NULL,
            fair_prob REAL NOT NULL,
            market_bid REAL NOT NULL,
            market_ask REAL NOT NULL,
            edge REAL NOT NULL,
            recommended_side TEXT,
            recommended_price REAL,
            is_favorite_maker INTEGER NOT NULL
        )"""
    )
    con.commit()
    con.close()

    store = ShadowStore(db_path)
    try:
        cols = {row["name"] for row in store.con.execute("PRAGMA table_info(sbe_weather_signals)").fetchall()}
        assert "ladder_gap" in cols
        sig = weather_anchor.WeatherSignal(
            ticker="KXHIGHMIA-26DEC16-B73.5",
            event_ticker="KXHIGHMIA-26DEC16",
            series_ticker="KXHIGHMIA",
            icao="KMIA",
            strike_type="between",
            floor_strike=73.0,
            cap_strike=74.0,
            fair_prob=0.0076,
            market_bid=0.03,
            market_ask=0.08,
            edge_vs_mid=-0.0474,
            hard_bound_state="open",
            is_stale_quote=False,
            favorite_side="no",
            favorite_maker_bid=0.97,
            favorite_ev_per_contract=0.0224,
            lip_reward_day=0.0,
        )
        rep = weather_anchor.WeatherEventReport(
            event_ticker="KXHIGHMIA-26DEC16",
            series_ticker="KXHIGHMIA",
            icao="KMIA",
            target_date=dt.date(2026, 12, 16),
            observed_max_f=69.5,
            observed_min_f=64.0,
            forecast_rem_max_f=70.5,
            forecast_rem_min_f=68.0,
            remaining_hours=4.0,
            sigma_f=1.2,
            signals=[sig],
            ladder_gap=0.609,
        )
        store.insert_weather_signal(1_797_700_000.0, sig, rep)
        store.commit()
        row = store.con.execute("SELECT recommended_side, ladder_gap FROM sbe_weather_signals").fetchone()
        assert row["recommended_side"] == "no"
        assert abs(row["ladder_gap"] - 0.609) < 1e-9
    finally:
        store.close()


def _ask_for(tmp_path, contracts, target_cost):
    t0 = 1_797_600_000.0
    eng = SBEShadowEngine(KalshiClient(), ShadowConfig(db_path=str(tmp_path / "shadow.sqlite"), record_tape=False))
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-A", "EVA-26DEC18INDBYU", "Sports", "yes", 0.68, 0.70, 500.0, "EVA"), t0)
    eng._record_leg_snapshot(rfq_pricer.LegQuote("LEG-B", "EVB-26DEC18", "Politics", "yes", 0.78, 0.80, 500.0, "EVB"), t0)
    legs = [sbe.RfqLeg("yes", None, "EVA-26DEC18INDBYU", "LEG-A"), sbe.RfqLeg("yes", None, "EVB-26DEC18", "LEG-B")]
    eng.handle_main_event(replace(_make_rfq("rfq-1", "MVE-1", legs, t0), contracts=contracts, target_cost=target_cost), now_ts=t0)
    row = dict(eng.store.con.execute("SELECT * FROM sbe_rfq_signals").fetchone())
    at_risk = eng.game_exposure.exposure_for("26DEC18INDBYU")
    eng.store.close()
    return row, at_risk


def test_rfq_for_a_small_dollar_amount_is_sized_from_the_dollars(tmp_path):
    row, at_risk = _ask_for(tmp_path, None, 5.0)
    assert row["should_quote"] == 1
    bid = min(b for b in (row["yes_bid"], row["no_bid"]) if b > 0)
    assert row["contracts"] == int(5.0 / bid)
    assert at_risk > 4.0


def test_rfq_for_a_large_dollar_amount_is_refused_by_the_size_cap(tmp_path):
    row, at_risk = _ask_for(tmp_path, None, 100.0)
    assert row["should_quote"] == 0
    assert "exceeds_risk_or_kelly_cap" in row["reject_reasons"]
    assert at_risk == 0.0


@pytest.mark.parametrize("contracts, target_cost, sized", [(5.0, 100.0, 5), (5.0, 0.0, 5), (None, None, 1)])
def test_rfq_with_a_contract_count_or_no_size_is_sized_as_before(tmp_path, contracts, target_cost, sized):
    row, _ = _ask_for(tmp_path, contracts, target_cost)
    assert (row["should_quote"], row["contracts"]) == (1, sized)


def _engine(tmp_path, **settings):
    return SBEShadowEngine(KalshiClient(), ShadowConfig(db_path=str(tmp_path / "shadow.sqlite"), record_tape=False, **settings))


def _trade(ticker, yes_price, count, taker_side, ts):
    return sbe.TradeEvent(
        sid=2, seq=1, sending_ts_ms=int(ts * 1000), request_id=0, market_ticker=ticker, count=count,
        event_ts_ms=int(ts * 1000), yes_price=yes_price, taker_side=taker_side, is_block_trade=False, trade_id="d" * 32,
    )


def _book(ticker, yes, no, ts):
    return sbe.OrderbookSnapshot(
        sid=1, seq=1, sending_ts_ms=int(ts * 1000), request_id=0, clock=1, market_id=None, market_ticker=ticker,
        yes_levels=yes, no_levels=no,
    )


@pytest.mark.parametrize("closing", [True, False])
def test_partly_filled_quote_is_moved_at_the_size_still_unfilled(tmp_path, closing):
    t0, ticker = 1_796_370_000.0, "KXTEST-26DEC10-A"
    eng = _engine(tmp_path)
    eng.programs[ticker] = Program(ticker, "KXTEST", 100.0, 100.0, 0.5, t0 - 3600, t0 + 86400)
    eng.shield.set_program(eng.programs[ticker])
    before = _book(ticker, [(0.60, 1000.0)], [(0.30, 1000.0)], t0)
    eng.books.apply_snapshot(before)
    if closing:
        eng.held_positions[(ticker, "no")] = 100.0
    cid = eng.place_shadow_lp_quote(ticker, "yes", 0.60, 100.0, 0.0, 100.0, closing=closing, now_ts=t0)
    eng.handle_main_event(before, now_ts=t0)
    share_of_100 = eng.shield.accrual.current_share(cid)

    eng.handle_main_event(_trade(ticker, 0.60, 60.0, "no", t0 + 1), now_ts=t0 + 1)
    eng.handle_main_event(before, now_ts=t0 + 2)
    assert 0.0 < eng.shield.accrual.current_share(cid) < share_of_100

    after = _book(ticker, [(0.61, 1000.0)], [(0.30, 1000.0)], t0 + 30)
    eng.books.apply_snapshot(after)
    eng.handle_main_event(after, now_ts=t0 + 30)

    old, new = eng.store.con.execute(
        "SELECT status, price, contracts FROM sbe_lp_quotes WHERE side='yes' ORDER BY placed_ts").fetchall()
    assert tuple(old) == ("requoted", 0.60, 100.0)
    assert tuple(new) == ("resting", 0.61, 40.0)
    eng.store.close()


class _Connected:
    connected = True

    async def subscribe(self, channels, market_tickers=None):
        pass


def _run_once(loop, *args):
    async def once():
        stop = asyncio.Event()
        task = asyncio.create_task(loop(*args, stop))
        await asyncio.sleep(0.2)
        stop.set()
        await task
    asyncio.run(once())


def _crypto_order_after_one_scan(tmp_path, monkeypatch, closes_in):
    eng = _engine(tmp_path)
    opportunity = crypto_pricer.LipQuoteOpportunity(
        ticker="KXBTCD-26DEC1015-T50000", event_ticker="KXBTCD-26DEC1015", series_ticker="KXBTCD", strike=50000.0,
        fair_prob=0.60, market_bid=0.40, market_ask=0.42, edge_vs_mid=0.19, delta=0.0005, delta_cancel_usd=20.0,
        maker_fee_rate=0.0, lip_reward_day=0.0, implied_vol=1.2)
    surface = crypto_pricer.EventVolSurface(
        event_ticker="KXBTCD-26DEC1015", series_ticker="KXBTCD", index_id="BRTI", spot=50100.0, tau_sec=closes_in,
        realized_vol=0.5, atm_implied_vol=1.2, strike_vols={}, anomalies=[], opportunities=[opportunity])
    monkeypatch.setattr(crypto_pricer, "scan_live_crypto", lambda client: [surface])
    started = time.time()
    _run_once(eng._crypto_loop, _Connected())
    assert list(eng.crypto_orders) == [opportunity.ticker]
    return eng, started


def _spot(value, ts):
    return sbe.CfBenchmarks5HzEvent(
        sid=1, seq=1, sending_ts_ms=int(ts * 1000), request_id=0, source_ts_ms=int(ts * 1000),
        received_at_ms=int(ts * 1000), value_usd=value, index_id="BRTI", raw_data="{}")


def _signal(eng):
    return tuple(eng.store.con.execute("SELECT status, cancel_reason FROM sbe_crypto_signals").fetchone())


def test_unfilled_crypto_order_expires_when_its_market_closes(tmp_path, monkeypatch):
    eng, started = _crypto_order_after_one_scan(tmp_path, monkeypatch, 600.0)
    eng.handle_feed_event(_spot(50100.0, started + 590), now_ts=started + 590)
    assert _signal(eng) == ("resting", None)
    eng.handle_feed_event(_spot(40000.0, started + 5400), now_ts=started + 5400)
    assert _signal(eng) == ("expired", None)
    assert not eng.crypto_orders and not eng.crypto_ghosts
    eng.store.close()


def test_crypto_order_pulled_just_before_the_close_stays_recorded_as_pulled(tmp_path, monkeypatch):
    eng, started = _crypto_order_after_one_scan(tmp_path, monkeypatch, 600.0)
    eng.handle_feed_event(_spot(40000.0, started + 590), now_ts=started + 590)
    eng.handle_feed_event(_spot(40000.0, started + 5400), now_ts=started + 5400)
    assert _signal(eng)[0] == "delta_cancelled"
    assert not eng.crypto_orders
    eng.store.close()


def _side_quote(ticker, side="yes", closing=False):
    return SideQuote(ticker, side, 0.50, 100, 0.1, 5.0, 0.0 if closing else 50.0, 100.0, closing)


def _refresh(eng, monkeypatch, ranked):
    now = time.time()
    programs = {sq.ticker: Program(sq.ticker, sq.ticker.split("-")[0], 100.0, 100.0, 0.5, now - 3600, now + 86400) for sq in ranked}
    monkeypatch.setattr(eng, "_select_lp_candidates", lambda: (programs, {}, ranked))
    _run_once(eng._lp_refresh_loop, _Connected())
    return sorted(st.quote.ticker for st in eng.shadow_orders.values())


def _rest(eng, tickers):
    for ticker in tickers:
        assert eng.place_shadow_lp_quote(ticker, "yes", 0.50, 100.0, 100.0, 100.0)


def test_quotes_already_resting_do_not_use_the_budget_twice(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    resting = [f"{c * 8}-1-A" for c in "ABC"]
    new = [f"{c * 8}-1-A" for c in "DEFGHI"]
    _rest(eng, resting)
    quoted = _refresh(eng, monkeypatch, [_side_quote(t) for t in resting + new])
    assert quoted == resting + new[:3]
    eng.store.close()


def test_quotes_already_resting_count_towards_the_family_cap(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    resting = [f"SAMENEWS{i}-1-A" for i in range(3)]
    _rest(eng, resting)
    quoted = _refresh(eng, monkeypatch, [_side_quote(f"SAMENEWS{i}-1-A") for i in range(3, 6)])
    assert quoted == resting
    eng.store.close()


def test_a_full_family_does_not_stop_an_offer_on_a_held_position(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    resting = [f"SAMENEWS{i}-1-A" for i in range(3)]
    _rest(eng, resting)
    quoted = _refresh(eng, monkeypatch, [_side_quote("SAMENEWS9-1-A", "no", closing=True)])
    assert quoted == resting + ["SAMENEWS9-1-A"]
    eng.store.close()
