from __future__ import annotations

import math
import struct
from uuid import UUID

import pytest

from pmbot.kalshi.sbe import (
    SCHEMA_ID,
    SCHEMA_VERSION,
    TEMPLATE_BLOCK_LENGTHS,
    BatchQuoteAcceptedEvent,
    BatchQuoteAcceptedItem,
    BatchQuoteCreatedEvent,
    BatchQuoteExecutedEvent,
    BatchQuoteItem,
    CfBenchmarks5HzEvent,
    CfBenchmarksEvent,
    FillEvent,
    IndexAverageWindow,
    MarketPositionEvent,
    OrderbookDelta,
    OrderbookSnapshot,
    OrderGroupUpdateEvent,
    PythValueEvent,
    QuoteAcceptedEvent,
    QuoteCreatedEvent,
    QuoteExecutedEvent,
    RfqBatchBestQuoteItem,
    RfqBatchBestQuotesEvent,
    RfqBatchCreatedEvent,
    RfqBatchDeletedEvent,
    RfqBatchExecutedEvent,
    RfqBatchItem,
    RfqCreatedEvent,
    RfqDeletedEvent,
    RfqLeg,
    SBEDecodeError,
    TickerEvent,
    TradeEvent,
    UserOrderEvent,
    decode_sbe,
)

INT64_NULL = -(1 << 63)
UUID_A = UUID("11223344-5566-7788-99aa-bbccddeeff00")
UUID_B = UUID("ffeeddcc-bbaa-9988-7766-554433221100")
HASH_A = bytes(range(32))
HASH_B = bytes(range(32, 64))


def _hdr(block_length: int, template_id: int, schema_id: int = SCHEMA_ID, version: int = SCHEMA_VERSION) -> bytes:
    return struct.pack("<4H", block_length, template_id, schema_id, version)


def _utf8(text: str | bytes) -> bytes:
    raw = text.encode("utf-8") if isinstance(text, str) else text
    return struct.pack("<I", len(raw)) + raw


def _group(block_length: int, count: int) -> bytes:
    return struct.pack("<HI", block_length, count)


def _frame(template_id: int, fixed: bytes, tail: bytes = b"", *, extra_fixed: bytes = b"") -> bytes:
    block = fixed + extra_fixed
    return _hdr(len(block), template_id) + block + tail


def _f64_bits(value: float) -> int:
    return struct.unpack("<q", struct.pack("<d", value))[0]


def test_template_block_lengths_match_spec():
    expected = {
        1: 57,
        2: 75,
        3: 83,
        4: 68,
        5: 118,
        6: 121,
        7: 173,
        8: 105,
        9: 50,
        16: 95,
        17: 94,
        18: 160,
        19: 158,
        20: 117,
        21: 77,
        22: 76,
        23: 85,
        24: 63,
        25: 118,
        26: 85,
        27: 85,
        32: 78,
        33: 57,
        34: 57,
    }
    assert TEMPLATE_BLOCK_LENGTHS == expected


def test_decode_orderbook_snapshot_and_absent_market_id():
    fixed = struct.pack("<QQqQQB16s", 7, 1, 1_700_000_000_000, 99, 42, 1, UUID_A.bytes)
    yes_grp = _group(10, 2) + struct.pack("<Hq", 4500, 12500) + struct.pack("<Hq", 4400, 30050)
    no_grp = _group(10, 1) + struct.pack("<Hq", 5300, 8000)
    ev = decode_sbe(_frame(1, fixed, yes_grp + no_grp + _utf8("KXTEST-YES")))
    assert ev == OrderbookSnapshot(
        sid=7,
        seq=1,
        sending_ts_ms=1_700_000_000_000,
        request_id=99,
        clock=42,
        market_id=str(UUID_A),
        market_ticker="KXTEST-YES",
        yes_levels=[(0.45, 125.0), (0.44, 300.5)],
        no_levels=[(0.53, 80.0)],
    )

    fixed_absent = struct.pack("<QQqQQB16s", 7, 0, 1_700_000_000_001, 0, 43, 0, b"\x00" * 16)
    ev2 = decode_sbe(_frame(1, fixed_absent, _group(10, 0) + _group(10, 0) + _utf8("KXEMPTY")))
    assert ev2.seq is None
    assert ev2.request_id is None
    assert ev2.market_id is None
    assert ev2.yes_levels == [] and ev2.no_levels == []


def test_decode_orderbook_delta_and_owner_delta():
    fixed = struct.pack("<QQqQQ16sHqBq", 2, 10, 1_700_000_000_100, 0, 50, UUID_A.bytes, 5550, -2575, 2, INT64_NULL)
    ev = decode_sbe(_frame(2, fixed, _utf8("KXDELTA-1")))
    assert ev == OrderbookDelta(
        sid=2,
        seq=10,
        sending_ts_ms=1_700_000_000_100,
        request_id=None,
        clock=50,
        market_id=str(UUID_A),
        market_ticker="KXDELTA-1",
        price=0.555,
        delta=-25.75,
        side="no",
        updated_ts_ms=None,
        subaccount=None,
        client_order_id="",
    )

    owner_fixed = struct.pack(
        "<QQqQQ16sHqBqq", 2, 11, 1_700_000_000_200, 5, 51, UUID_B.bytes, 4200, 1000, 1, 1_700_000_000_199, 3
    )
    owner_ev = decode_sbe(_frame(3, owner_fixed, _utf8("KXDELTA-1") + _utf8("coid-123")))
    assert owner_ev == OrderbookDelta(
        sid=2,
        seq=11,
        sending_ts_ms=1_700_000_000_200,
        request_id=5,
        clock=51,
        market_id=str(UUID_B),
        market_ticker="KXDELTA-1",
        price=0.42,
        delta=10.0,
        side="yes",
        updated_ts_ms=1_700_000_000_199,
        subaccount=3,
        client_order_id="coid-123",
    )


def test_decode_trade():
    fixed = struct.pack("<QQqQqqHBB16s", 3, 20, 1_700_000_001_000, 12, 1550, 1_700_000_000_950, 6100, 1, 1, UUID_A.bytes)
    ev = decode_sbe(_frame(4, fixed, _utf8("KXTRADE-1")))
    assert ev == TradeEvent(
        sid=3,
        seq=20,
        sending_ts_ms=1_700_000_001_000,
        request_id=12,
        market_ticker="KXTRADE-1",
        count=15.5,
        event_ts_ms=1_700_000_000_950,
        yes_price=0.61,
        taker_side="yes",
        is_block_trade=True,
        trade_id=str(UUID_A),
    )


def test_decode_ticker():
    fixed = struct.pack(
        "<QQqQ16s8q3H",
        4,
        30,
        1_700_000_002_000,
        0,
        UUID_A.bytes,
        500_000,
        120_000,
        2_500,
        600,
        10_000,
        15_000,
        250,
        1_700_000_001_999,
        5100,
        5000,
        5200,
    )
    ev = decode_sbe(_frame(5, fixed, _utf8("KXTICKER-1")))
    assert ev == TickerEvent(
        sid=4,
        seq=30,
        sending_ts_ms=1_700_000_002_000,
        request_id=None,
        market_id=str(UUID_A),
        market_ticker="KXTICKER-1",
        price=0.51,
        yes_bid=0.50,
        yes_ask=0.52,
        yes_bid_size=100.0,
        yes_ask_size=150.0,
        last_trade_size=2.5,
        volume=5000.0,
        open_interest=1200.0,
        dollar_volume=2500,
        dollar_open_interest=600,
        event_ts_ms=1_700_000_001_999,
    )


def test_decode_fill_subaccount_zero_and_absent():
    fixed = struct.pack(
        "<QQqQi5q5Bq16s16s",
        5,
        0,
        1_700_000_003_000,
        7,
        2,
        1_700_000_002_900,
        4800,
        500,
        35_000,
        -1500,
        0,
        1,
        2,
        4,
        1,
        0,
        UUID_A.bytes,
        UUID_B.bytes,
    )
    ev = decode_sbe(_frame(6, fixed, _utf8("KXFILL-1") + _utf8("my-coid")))
    assert ev == FillEvent(
        sid=5,
        seq=None,
        sending_ts_ms=1_700_000_003_000,
        request_id=7,
        exchange_index=2,
        event_ts_ms=1_700_000_002_900,
        yes_price=0.48,
        count=5.0,
        fee_cost=0.035,
        post_position=-15.0,
        is_taker=False,
        side="yes",
        purchased_side="no",
        action="sell_to_close",
        subaccount=0,
        trade_id=str(UUID_A),
        order_id=str(UUID_B),
        market_ticker="KXFILL-1",
        client_order_id="my-coid",
    )

    fixed_no_sub = struct.pack(
        "<QQqQi5q5Bq16s16s",
        5,
        0,
        1_700_000_003_000,
        0,
        0,
        1_700_000_002_900,
        4800,
        500,
        0,
        500,
        1,
        2,
        2,
        0,
        0,
        0,
        UUID_A.bytes,
        UUID_B.bytes,
    )
    ev2 = decode_sbe(_frame(6, fixed_no_sub, _utf8("KXFILL-1") + _utf8("")))
    assert ev2.subaccount is None
    assert ev2.action == ""
    assert ev2.client_order_id == ""


def test_decode_user_order_present_and_absent_optionals():
    fixed = struct.pack(
        "<QQqQ16s16si3Bq3Q4q2BBqBqBqBq",
        6,
        0,
        1_700_000_004_000,
        1,
        UUID_A.bytes,
        UUID_B.bytes,
        0,
        1,
        1,
        1,
        3900,
        200,
        800,
        1000,
        0,
        780_000,
        0,
        12_000,
        1,
        8,
        1,
        1_700_000_000_000,
        1,
        1_700_000_003_500,
        0,
        0,
        1,
        0,
    )
    ev = decode_sbe(_frame(7, fixed, _utf8("KXORD-1") + _utf8("coid-1") + _utf8("grp-1")))
    assert ev == UserOrderEvent(
        sid=6,
        seq=None,
        sending_ts_ms=1_700_000_004_000,
        request_id=1,
        order_id=str(UUID_A),
        user_id=str(UUID_B),
        exchange_index=0,
        status="resting",
        side="yes",
        outcome_side="yes",
        yes_price=0.39,
        fill_count=2.0,
        remaining_count=8.0,
        initial_count=10.0,
        taker_fill_cost=0.0,
        maker_fill_cost=0.78,
        taker_fees=0.0,
        maker_fees=0.012,
        self_trade_prevention_type="taker_at_cross",
        last_update_reason="trade",
        created_ts_ms=1_700_000_000_000,
        last_updated_ts_ms=1_700_000_003_500,
        expiration_ts_ms=None,
        subaccount=0,
        market_ticker="KXORD-1",
        client_order_id="coid-1",
        order_group_id="grp-1",
    )

    fixed_nulls = struct.pack(
        "<QQqQ16s16si3Bq3Q4q2BBqBqBqBq",
        6,
        0,
        1_700_000_004_000,
        0,
        UUID_A.bytes,
        UUID_B.bytes,
        1,
        2,
        2,
        2,
        10500,
        0,
        0,
        500,
        0,
        0,
        0,
        0,
        255,
        255,
        0,
        0,
        0,
        0,
        1,
        1_700_000_099_000,
        0,
        0,
    )
    ev2 = decode_sbe(_frame(7, fixed_nulls, _utf8("KXORD-2") + _utf8("") + _utf8("")))
    assert ev2.status == "canceled"
    assert ev2.yes_price == pytest.approx(1.05)
    assert ev2.self_trade_prevention_type is None
    assert ev2.last_update_reason is None
    assert ev2.created_ts_ms is None
    assert ev2.last_updated_ts_ms is None
    assert ev2.expiration_ts_ms == 1_700_000_099_000
    assert ev2.subaccount is None


def test_decode_market_position():
    fixed = struct.pack(
        "<QQqQ16s6qBq",
        8,
        0,
        1_700_000_005_000,
        0,
        UUID_B.bytes,
        -2500,
        11_250_000,
        -1_500_000,
        45_000,
        20_000,
        7500,
        1,
        2,
    )
    ev = decode_sbe(_frame(8, fixed, _utf8("KXPOS-1")))
    assert ev == MarketPositionEvent(
        sid=8,
        seq=None,
        sending_ts_ms=1_700_000_005_000,
        request_id=None,
        user_id=str(UUID_B),
        market_ticker="KXPOS-1",
        position=-25.0,
        position_cost=11.25,
        realized_pnl=-1.5,
        fees_paid=0.045,
        position_fee_cost=0.02,
        volume=75.0,
        subaccount=2,
    )


def test_decode_order_group_updates():
    fixed = struct.pack("<QQqQBBqq", 9, 4, 1_700_000_006_000, 3, 5, 1, 50_000, 1_700_000_005_999)
    ev = decode_sbe(_frame(9, fixed, _utf8("og-abc")))
    assert ev == OrderGroupUpdateEvent(
        sid=9,
        seq=4,
        sending_ts_ms=1_700_000_006_000,
        request_id=3,
        event_type="limit_updated",
        contracts_limit=500.0,
        ts_ms=1_700_000_005_999,
        order_group_id="og-abc",
    )

    fixed_triggered = struct.pack("<QQqQBBqq", 9, 5, 1_700_000_006_100, 0, 2, 0, 0, 1_700_000_006_050)
    ev2 = decode_sbe(_frame(9, fixed_triggered, _utf8("og-abc")))
    assert ev2.event_type == "triggered"
    assert ev2.contracts_limit is None


def test_decode_rfq_created_and_deleted():
    fixed = struct.pack("<QQqQ32sqIBqBqB", 16, 1, 1_700_000_010_000, 2, HASH_A, 1_700_000_010, 500, 1, 1000, 1, 5500, 0)
    legs = (
        _group(10, 2)
        + struct.pack("<BBq", 1, 1, 6000)
        + _utf8("EV-1")
        + _utf8("MKT-1")
        + struct.pack("<BBq", 2, 0, 0)
        + _utf8("EV-2")
        + _utf8("MKT-2")
    )
    tail = legs + _utf8("rfq-1") + _utf8("MVE-1") + _utf8("EV-MVE") + _utf8("COL-1") + _utf8("batch-1")
    ev = decode_sbe(_frame(16, fixed, tail))
    assert ev == RfqCreatedEvent(
        sid=16,
        seq=1,
        sending_ts_ms=1_700_000_010_000,
        request_id=2,
        rfq_id="rfq-1",
        market_ticker="MVE-1",
        event_ticker="EV-MVE",
        mve_collection_ticker="COL-1",
        rfq_batch_id="batch-1",
        creator_id=HASH_A.hex(),
        created_ts_ns=1_700_000_010_000_000_500,
        contracts=10.0,
        target_cost=0.55,
        allowed_leg_misses=0,
        legs=[
            RfqLeg(side="yes", yes_settlement_value=0.60, event_ticker="EV-1", market_ticker="MKT-1"),
            RfqLeg(side="no", yes_settlement_value=None, event_ticker="EV-2", market_ticker="MKT-2"),
        ],
    )

    del_fixed = struct.pack("<QQqQ32sqIBqBq", 16, 2, 1_700_000_011_000, 0, HASH_A, -62_135_596_800, 0, 0, 0, 1, 0)
    del_tail = _utf8("rfq-1") + _utf8("MVE-1") + _utf8("") + _utf8("")
    ev_del = decode_sbe(_frame(17, del_fixed, del_tail))
    assert ev_del == RfqDeletedEvent(
        sid=16,
        seq=2,
        sending_ts_ms=1_700_000_011_000,
        request_id=None,
        rfq_id="rfq-1",
        market_ticker="MVE-1",
        event_ticker="",
        rfq_batch_id="",
        creator_id=HASH_A.hex(),
        deleted_ts_ns=-62_135_596_800 * 1_000_000_000,
        contracts=None,
        target_cost=0.0,
    )


def test_decode_quote_created_accepted_executed():
    qc_fixed = struct.pack(
        "<QQqQ32s32sqIqqBqBqBqBq",
        18,
        1,
        1_700_000_012_000,
        4,
        HASH_A,
        HASH_B,
        1_700_000_012,
        123,
        4800,
        5200,
        1,
        5000,
        0,
        0,
        1,
        240000,
        1,
        0,
    )
    qc = decode_sbe(_frame(18, qc_fixed, _utf8("q-1") + _utf8("rfq-1") + _utf8("MKT-1") + _utf8("EV-1")))
    assert qc == QuoteCreatedEvent(
        sid=18,
        seq=1,
        sending_ts_ms=1_700_000_012_000,
        request_id=4,
        quote_id="q-1",
        rfq_id="rfq-1",
        market_ticker="MKT-1",
        event_ticker="EV-1",
        quote_creator_id=HASH_A.hex(),
        rfq_creator_id=HASH_B.hex(),
        created_ts_ns=1_700_000_012_000_000_123,
        yes_bid=0.48,
        no_bid=0.52,
        yes_contracts_offered=50.0,
        no_contracts_offered=None,
        rfq_target_cost=24.0,
        subaccount=0,
    )

    qa_fixed = struct.pack(
        "<QQqQ32s32sBBqqqBqBqBqBq",
        18,
        2,
        1_700_000_013_000,
        0,
        HASH_A,
        HASH_B,
        255,
        1,
        2500,
        4800,
        5200,
        1,
        5000,
        1,
        5000,
        0,
        0,
        0,
        0,
    )
    qa = decode_sbe(_frame(19, qa_fixed, _utf8("q-1") + _utf8("rfq-1") + _utf8("MKT-1") + _utf8("")))
    assert qa == QuoteAcceptedEvent(
        sid=18,
        seq=2,
        sending_ts_ms=1_700_000_013_000,
        request_id=None,
        quote_id="q-1",
        rfq_id="rfq-1",
        market_ticker="MKT-1",
        event_ticker="",
        quote_creator_id=HASH_A.hex(),
        rfq_creator_id=HASH_B.hex(),
        accepted_side=None,
        contracts_accepted=25.0,
        yes_bid=0.48,
        no_bid=0.52,
        yes_contracts_offered=50.0,
        no_contracts_offered=50.0,
        rfq_target_cost=None,
        subaccount=None,
    )

    qe_fixed = struct.pack("<QQqQ32s32sqIBq", 18, 3, 1_700_000_014_000, 9, HASH_A, HASH_B, 1_700_000_014, 999, 1, 7)
    qe_tail = _utf8("q-1") + _utf8("rfq-1") + _utf8("ord-1") + _utf8("coid-9") + _utf8("MKT-1") + _utf8("batch-9")
    qe = decode_sbe(_frame(20, qe_fixed, qe_tail))
    assert qe == QuoteExecutedEvent(
        sid=18,
        seq=3,
        sending_ts_ms=1_700_000_014_000,
        request_id=9,
        quote_id="q-1",
        rfq_id="rfq-1",
        order_id="ord-1",
        client_order_id="coid-9",
        market_ticker="MKT-1",
        rfq_batch_id="batch-9",
        quote_creator_id=HASH_A.hex(),
        rfq_creator_id=HASH_B.hex(),
        executed_ts_ns=1_700_000_014_000_000_999,
        subaccount=7,
    )


def test_decode_batch_rfq_templates_21_through_27():
    b21_fixed = struct.pack("<QQqQ32sqIB", 21, 1, 1_700_000_021_000, 0, HASH_A, 1_700_000_021, 1, 255)
    b21_legs = _group(10, 1) + struct.pack("<BBq", 1, 1, 7500) + _utf8("EV-L") + _utf8("MKT-L")
    b21_rfqs = (
        _group(18, 1)
        + struct.pack("<BqBq", 1, 1000, 0, 0)
        + _group(8, 2)
        + struct.pack("<qq", 0, 1)
        + _utf8("rfq-a")
        + _utf8("MKT-A")
        + _utf8("EV-A")
        + _utf8("COL-A")
    )
    ev21 = decode_sbe(_frame(21, b21_fixed, b21_legs + b21_rfqs + _utf8("batch-21")))
    assert ev21 == RfqBatchCreatedEvent(
        sid=21,
        seq=1,
        sending_ts_ms=1_700_000_021_000,
        request_id=None,
        rfq_batch_id="batch-21",
        creator_id=HASH_A.hex(),
        created_ts_ns=1_700_000_021_000_000_001,
        allowed_leg_misses=None,
        legs=[RfqLeg("yes", 0.75, "EV-L", "MKT-L")],
        rfqs=[RfqBatchItem("rfq-a", "MKT-A", "EV-A", "COL-A", 10.0, None, [0, 1])],
    )

    b22_fixed = struct.pack("<QQqQ32sqI", 21, 2, 1_700_000_022_000, 0, HASH_A, 1_700_000_022, 2)
    b22_tail = _group(0, 2) + _utf8("rfq-a") + _utf8("rfq-b") + _utf8("batch-21")
    ev22 = decode_sbe(_frame(22, b22_fixed, b22_tail))
    assert ev22 == RfqBatchDeletedEvent(
        sid=21,
        seq=2,
        sending_ts_ms=1_700_000_022_000,
        request_id=None,
        rfq_batch_id="batch-21",
        creator_id=HASH_A.hex(),
        deleted_ts_ns=1_700_000_022_000_000_002,
        rfq_ids=["rfq-a", "rfq-b"],
    )

    b23_fixed = struct.pack("<QQqQ32sqIBq", 21, 3, 1_700_000_023_000, 0, HASH_A, 1_700_000_023, 3, 1, 1)
    b23_quotes = (
        _group(43, 1)
        + struct.pack("<qqBqBqBq", 4000, 6000, 1, 2000, 0, 0, 1, 100000)
        + _utf8("bq-1")
        + _utf8("rfq-a")
        + _utf8("MKT-A")
        + _utf8("EV-A")
    )
    ev23 = decode_sbe(_frame(23, b23_fixed, b23_quotes + _utf8("batch-q-1") + _utf8("batch-21")))
    assert ev23 == BatchQuoteCreatedEvent(
        sid=21,
        seq=3,
        sending_ts_ms=1_700_000_023_000,
        request_id=None,
        batch_quote_id="batch-q-1",
        rfq_batch_id="batch-21",
        quote_creator_id=HASH_A.hex(),
        created_ts_ns=1_700_000_023_000_000_003,
        subaccount=1,
        quotes=[BatchQuoteItem("bq-1", "rfq-a", "MKT-A", "EV-A", 0.40, 0.60, 20.0, None, 10.0)],
    )

    b24_fixed = struct.pack("<QQqQQqIBBBq", 21, 4, 1_700_000_024_000, 0, 7, 1_700_000_024, 4, 1, 0, 0, 0)
    b24_rfqs = (
        _group(54, 1)
        + struct.pack("<BqBqBqBqBqBq", 1, 4500, 0, 0, 1, 1000, 1, 1000, 0, 0, 1, 45000)
        + _utf8("rfq-a")
        + _utf8("MKT-A")
        + _utf8("EV-A")
    )
    ev24 = decode_sbe(_frame(24, b24_fixed, b24_rfqs + _utf8("batch-21") + _utf8("cli-batch-1")))
    assert ev24 == RfqBatchBestQuotesEvent(
        sid=21,
        seq=4,
        sending_ts_ms=1_700_000_024_000,
        request_id=None,
        rfq_batch_id="batch-21",
        client_batch_id="cli-batch-1",
        version=7,
        updated_ts_ns=1_700_000_024_000_000_004,
        yes_complete=True,
        no_complete=False,
        subaccount=None,
        rfqs=[RfqBatchBestQuoteItem("rfq-a", "MKT-A", "EV-A", 0.45, None, 10.0, 10.0, None, 4.5)],
    )

    b25_fixed = struct.pack("<QQqQ32s32sBqIBq", 21, 5, 1_700_000_025_000, 0, HASH_A, HASH_B, 2, 1_700_000_025, 5, 1, 4)
    b25_quotes = (
        _group(52, 1)
        + struct.pack("<BqqqBqBqBq", 1, 1500, 4100, 5900, 1, 1500, 1, 1500, 0, 0)
        + _utf8("bq-1")
        + _utf8("rfq-a")
        + _utf8("MKT-A")
        + _utf8("")
    )
    ev25 = decode_sbe(_frame(25, b25_fixed, b25_quotes + _utf8("batch-q-1") + _utf8("batch-21")))
    assert ev25 == BatchQuoteAcceptedEvent(
        sid=21,
        seq=5,
        sending_ts_ms=1_700_000_025_000,
        request_id=None,
        batch_quote_id="batch-q-1",
        rfq_batch_id="batch-21",
        quote_creator_id=HASH_A.hex(),
        rfq_creator_id=HASH_B.hex(),
        accepted_side="no",
        accepted_ts_ns=1_700_000_025_000_000_005,
        subaccount=4,
        quotes=[BatchQuoteAcceptedItem("bq-1", "rfq-a", "MKT-A", "", 15.0, 0.41, 0.59, 15.0, 15.0, None)],
    )

    b26_fixed = struct.pack("<QQqQ32sqIBq", 21, 6, 1_700_000_026_000, 0, HASH_B, 1_700_000_026, 6, 1, 0)
    b26_tail = (
        _group(0, 1)
        + _utf8("rfq-a")
        + _group(0, 1)
        + _utf8("rfq-b")
        + _utf8("batch-21")
        + _utf8("cli-batch-1")
        + _utf8("filled")
    )
    ev26 = decode_sbe(_frame(26, b26_fixed, b26_tail))
    assert ev26 == RfqBatchExecutedEvent(
        sid=21,
        seq=6,
        sending_ts_ms=1_700_000_026_000,
        request_id=None,
        rfq_batch_id="batch-21",
        client_batch_id="cli-batch-1",
        close_reason="filled",
        rfq_creator_id=HASH_B.hex(),
        executed_ts_ns=1_700_000_026_000_000_006,
        subaccount=0,
        executed_rfq_ids=["rfq-a"],
        failed_rfq_ids=["rfq-b"],
    )

    b27_fixed = struct.pack("<QQqQ32sqIBq", 21, 7, 1_700_000_027_000, 0, HASH_B, 1_700_000_027, 7, 0, 0)
    b27_tail = (
        _group(0, 1)
        + _utf8("rfq-a")
        + _group(0, 0)
        + _utf8("batch-q-1")
        + _utf8("batch-21")
        + _utf8("partial")
    )
    ev27 = decode_sbe(_frame(27, b27_fixed, b27_tail))
    assert ev27 == BatchQuoteExecutedEvent(
        sid=21,
        seq=7,
        sending_ts_ms=1_700_000_027_000,
        request_id=None,
        batch_quote_id="batch-q-1",
        rfq_batch_id="batch-21",
        close_reason="partial",
        rfq_creator_id=HASH_B.hex(),
        executed_ts_ns=1_700_000_027_000_000_007,
        subaccount=None,
        executed_rfq_ids=["rfq-a"],
        failed_rfq_ids=[],
    )


def test_decode_external_feeds_and_index_number8_variants():
    cf_fixed = struct.pack(
        "<QQqQqBqBqIqq",
        32,
        1,
        1_700_000_032_000,
        0,
        1_700_000_031_990,
        0,
        9_876_543_210_000,
        1,
        0,
        60,
        1_700_000_000_000,
        1_700_000_060_000,
    )
    win15 = _group(29, 1) + struct.pack(
        "<BqIqq", 2, _f64_bits(1.25e20), 15, 1_700_000_045_000, 1_700_000_060_000
    )
    ev32 = decode_sbe(_frame(32, cf_fixed, win15 + _utf8("BRTI") + _utf8(b"bad\xffutf8")))
    assert isinstance(ev32, CfBenchmarksEvent)
    assert ev32.value_usd == pytest.approx(98765.4321)
    assert ev32.avg_60s.value == 0.0 and math.copysign(1.0, ev32.avg_60s.value) == -1.0
    assert ev32.last_60s_avg_15min == IndexAverageWindow(1.25e20, 15, 1_700_000_045_000, 1_700_000_060_000)
    assert ev32.index_id == "BRTI"
    assert ev32.raw_data == "bad\ufffdutf8"

    cf5_fixed = struct.pack(
        "<QQqQqqBq", 33, 2, 1_700_000_033_000, 1, 1_700_000_032_990, 1_700_000_032_995, 2, _f64_bits(float("nan"))
    )
    ev33 = decode_sbe(_frame(33, cf5_fixed, _utf8("ETHUSD_RTI") + _utf8('{"v":3200}')))
    assert isinstance(ev33, CfBenchmarks5HzEvent)
    assert math.isnan(ev33.value_usd)
    assert ev33.index_id == "ETHUSD_RTI"
    assert ev33.raw_data == '{"v":3200}'

    pyth_fixed = struct.pack(
        "<QQqQqqBq", 34, 3, 1_700_000_034_000, 0, 1_700_000_033_980, 1_700_000_033_990, 2, _f64_bits(float("-inf"))
    )
    ev34 = decode_sbe(_frame(34, pyth_fixed, _utf8("SOL/USD")))
    assert isinstance(ev34, PythValueEvent)
    assert math.isinf(ev34.value_usd) and ev34.value_usd < 0
    assert ev34.underlying_ticker == "SOL/USD"


def test_forward_compatible_larger_root_and_group_block_lengths():
    fixed = struct.pack("<QQqQQB16s", 1, 1, 1000, 0, 10, 1, UUID_A.bytes)
    yes_grp = _group(18, 2) + struct.pack("<Hq", 5000, 1000) + b"\xaa" * 8 + struct.pack("<Hq", 4900, 2000) + b"\xbb" * 8
    no_grp = _group(14, 1) + struct.pack("<Hq", 4800, 500) + b"\xcc" * 4
    payload = _frame(1, fixed, yes_grp + no_grp + _utf8("KXFWD-1"), extra_fixed=b"\x99" * 16)
    ev = decode_sbe(payload)
    assert isinstance(ev, OrderbookSnapshot)
    assert ev.market_ticker == "KXFWD-1"
    assert ev.yes_levels == [(0.50, 10.0), (0.49, 20.0)]
    assert ev.no_levels == [(0.48, 5.0)]

    b22_fixed = struct.pack("<QQqQ32sqI", 21, 9, 2000, 0, HASH_A, 2, 0)
    b22_tail = _group(4, 1) + b"\x01\x02\x03\x04" + _utf8("rfq-z") + _utf8("batch-z")
    ev22 = decode_sbe(_frame(22, b22_fixed, b22_tail, extra_fixed=b"\xff" * 8))
    assert isinstance(ev22, RfqBatchDeletedEvent)
    assert ev22.rfq_ids == ["rfq-z"]
    assert ev22.rfq_batch_id == "batch-z"


def test_decode_rejects_malformed_truncated_and_wrong_schema_frames():
    with pytest.raises(SBEDecodeError, match="header"):
        decode_sbe(b"\x01\x02\x03")

    with pytest.raises(SBEDecodeError, match="schemaId"):
        decode_sbe(_hdr(57, 1, schema_id=2, version=1) + b"\x00" * 57)

    with pytest.raises(SBEDecodeError, match="version"):
        decode_sbe(_hdr(57, 1, schema_id=1, version=2) + b"\x00" * 57)

    with pytest.raises(SBEDecodeError, match="templateId"):
        decode_sbe(_hdr(8, 999) + b"\x00" * 8)

    with pytest.raises(SBEDecodeError, match="blockLength"):
        decode_sbe(_hdr(40, 1) + b"\x00" * 40)

    with pytest.raises(SBEDecodeError, match="truncated"):
        decode_sbe(_hdr(57, 1) + b"\x00" * 20)

    bad_side = struct.pack("<QQqQQ16sHqBq", 2, 1, 1000, 0, 1, UUID_A.bytes, 5000, 100, 9, INT64_NULL)
    with pytest.raises(SBEDecodeError, match="marketSide"):
        decode_sbe(_frame(2, bad_side, _utf8("KXBAD")))

    bad_utf8 = struct.pack("<QQqQQ16sHqBq", 2, 1, 1000, 0, 1, UUID_A.bytes, 5000, 100, 1, INT64_NULL)
    with pytest.raises(SBEDecodeError, match="UTF-8"):
        decode_sbe(_frame(2, bad_utf8, _utf8(b"\xff\xfe")))

    trunc_var = struct.pack("<QQqQQ16sHqBq", 2, 1, 1000, 0, 1, UUID_A.bytes, 5000, 100, 1, INT64_NULL)
    with pytest.raises(SBEDecodeError, match="truncated"):
        decode_sbe(_frame(2, trunc_var, struct.pack("<I", 50) + b"short"))

    bad_kind = struct.pack("<QQqQqqBq", 34, 1, 1000, 0, 1000, 1000, 9, 0)
    with pytest.raises(SBEDecodeError, match="indexNumberKind"):
        decode_sbe(_frame(34, bad_kind, _utf8("BTC/USD")))
