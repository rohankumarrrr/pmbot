from __future__ import annotations

import time

from pmbot.engines import rfq_pricer
from pmbot.kalshi import sbe
from pmbot.kalshi.client import KalshiClient
from pmbot.lp import Program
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
