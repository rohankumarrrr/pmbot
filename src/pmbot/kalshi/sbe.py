"""SBE v1 binary decoder for Kalshi Predictions WebSocket (`kalshi.predictions.sbe.v1`)."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Callable
from uuid import UUID

SCHEMA_ID = 1
SCHEMA_VERSION = 1
SUBPROTOCOL = "kalshi.predictions.sbe.v1"

_INT64_NULL = -(1 << 63)
_UINT8_NULL = 255
_MAX_VAR_LEN = 67_108_864

_MSG_HEADER = struct.Struct("<4H")
_GROUP_HEADER = struct.Struct("<HI")
_UINT32 = struct.Struct("<I")
_INT64 = struct.Struct("<q")
_FLOAT64 = struct.Struct("<d")

_S_SNAPSHOT = struct.Struct("<QQqQQB16s")
_S_LEVEL = struct.Struct("<Hq")
_S_DELTA = struct.Struct("<QQqQQ16sHqBq")
_S_OWNER_DELTA = struct.Struct("<QQqQQ16sHqBqq")
_S_TRADE = struct.Struct("<QQqQqqHBB16s")
_S_TICKER = struct.Struct("<QQqQ16s8q3H")
_S_FILL = struct.Struct("<QQqQi5q5Bq16s16s")
_S_USER_ORDER = struct.Struct("<QQqQ16s16si3Bq3Q4q2BBqBqBqBq")
_S_POSITION = struct.Struct("<QQqQ16s6qBq")
_S_ORDER_GROUP = struct.Struct("<QQqQBBqq")

_S_RFQ_CREATED = struct.Struct("<QQqQ32sqIBqBqB")
_S_RFQ_LEG = struct.Struct("<BBq")
_S_RFQ_DELETED = struct.Struct("<QQqQ32sqIBqBq")
_S_QUOTE_CREATED = struct.Struct("<QQqQ32s32sqIqqBqBqBqBq")
_S_QUOTE_ACCEPTED = struct.Struct("<QQqQ32s32sBBqqqBqBqBqBq")
_S_QUOTE_EXECUTED = struct.Struct("<QQqQ32s32sqIBq")

_S_RFQ_BATCH_CREATED = struct.Struct("<QQqQ32sqIB")
_S_RFQ_BATCH_ITEM = struct.Struct("<BqBq")
_S_RFQ_BATCH_DELETED = struct.Struct("<QQqQ32sqI")
_S_BATCH_QUOTE_CREATED = struct.Struct("<QQqQ32sqIBq")
_S_BATCH_QUOTE_ITEM = struct.Struct("<qqBqBqBq")
_S_RFQ_BATCH_BEST_QUOTES = struct.Struct("<QQqQQqIBBBq")
_S_RFQ_BATCH_BEST_ITEM = struct.Struct("<BqBqBqBqBqBq")
_S_BATCH_QUOTE_ACCEPTED = struct.Struct("<QQqQ32s32sBqIBq")
_S_BATCH_QUOTE_ACCEPTED_ITEM = struct.Struct("<BqqqBqBqBq")
_S_RFQ_BATCH_EXECUTED = struct.Struct("<QQqQ32sqIBq")

_S_CF_VALUE = struct.Struct("<QQqQqBqBqIqq")
_S_INDEX_WINDOW = struct.Struct("<BqIqq")
_S_INDEX_TICK = struct.Struct("<QQqQqqBq")

TEMPLATE_BLOCK_LENGTHS: dict[int, int] = {
    1: _S_SNAPSHOT.size,
    2: _S_DELTA.size,
    3: _S_OWNER_DELTA.size,
    4: _S_TRADE.size,
    5: _S_TICKER.size,
    6: _S_FILL.size,
    7: _S_USER_ORDER.size,
    8: _S_POSITION.size,
    9: _S_ORDER_GROUP.size,
    16: _S_RFQ_CREATED.size,
    17: _S_RFQ_DELETED.size,
    18: _S_QUOTE_CREATED.size,
    19: _S_QUOTE_ACCEPTED.size,
    20: _S_QUOTE_EXECUTED.size,
    21: _S_RFQ_BATCH_CREATED.size,
    22: _S_RFQ_BATCH_DELETED.size,
    23: _S_BATCH_QUOTE_CREATED.size,
    24: _S_RFQ_BATCH_BEST_QUOTES.size,
    25: _S_BATCH_QUOTE_ACCEPTED.size,
    26: _S_RFQ_BATCH_EXECUTED.size,
    27: _S_RFQ_BATCH_EXECUTED.size,
    32: _S_CF_VALUE.size,
    33: _S_INDEX_TICK.size,
    34: _S_INDEX_TICK.size,
}

_MARKET_SIDE = {1: "yes", 2: "no"}
_FILL_ACTION = {0: "", 1: "buy", 2: "sell", 3: "sell_partial", 4: "sell_to_close"}
_USER_ORDER_STATUS = {0: "unknown", 1: "resting", 2: "canceled", 3: "executed"}
_STP_TYPE = {1: "taker_at_cross", 2: "maker"}
_ORDER_UPDATE_REASON = {
    1: "decrease",
    2: "amend",
    3: "margin_cancel",
    4: "self_trade_cancel",
    5: "expiry_cancel",
    6: "close_cancel",
    7: "halt_cancel",
    8: "trade",
    9: "post_only_cross_cancel",
    10: "reduce_only_cancel",
    11: "settlement_bounds_cancel",
}
_GROUP_UPDATE_KIND = {
    1: "created",
    2: "triggered",
    3: "reset",
    4: "deleted",
    5: "limit_updated",
}


class SBEDecodeError(ValueError):
    """Raised when a binary SBE frame is truncated, malformed, or unsupported."""


@dataclass(slots=True)
class OrderbookSnapshot:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    clock: int
    market_id: str | None
    market_ticker: str
    yes_levels: list[tuple[float, float]]
    no_levels: list[tuple[float, float]]


@dataclass(slots=True)
class OrderbookDelta:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    clock: int
    market_id: str
    market_ticker: str
    price: float
    delta: float
    side: str
    updated_ts_ms: int | None
    subaccount: int | None = None
    client_order_id: str = ""


@dataclass(slots=True)
class TradeEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    market_ticker: str
    count: float
    event_ts_ms: int
    yes_price: float
    taker_side: str
    is_block_trade: bool
    trade_id: str


@dataclass(slots=True)
class TickerEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    market_id: str
    market_ticker: str
    price: float
    yes_bid: float
    yes_ask: float
    yes_bid_size: float
    yes_ask_size: float
    last_trade_size: float
    volume: float
    open_interest: float
    dollar_volume: int
    dollar_open_interest: int
    event_ts_ms: int


@dataclass(slots=True)
class FillEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    exchange_index: int
    event_ts_ms: int
    yes_price: float
    count: float
    fee_cost: float
    post_position: float
    is_taker: bool
    side: str
    purchased_side: str
    action: str
    subaccount: int | None
    trade_id: str
    order_id: str
    market_ticker: str
    client_order_id: str


@dataclass(slots=True)
class UserOrderEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    order_id: str
    user_id: str
    exchange_index: int
    status: str
    side: str
    outcome_side: str
    yes_price: float
    fill_count: float
    remaining_count: float
    initial_count: float
    taker_fill_cost: float
    maker_fill_cost: float
    taker_fees: float
    maker_fees: float
    self_trade_prevention_type: str | None
    last_update_reason: str | None
    created_ts_ms: int | None
    last_updated_ts_ms: int | None
    expiration_ts_ms: int | None
    subaccount: int | None
    market_ticker: str
    client_order_id: str
    order_group_id: str


@dataclass(slots=True)
class MarketPositionEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    user_id: str
    market_ticker: str
    position: float
    position_cost: float
    realized_pnl: float
    fees_paid: float
    position_fee_cost: float
    volume: float
    subaccount: int | None


@dataclass(slots=True)
class OrderGroupUpdateEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    event_type: str
    contracts_limit: float | None
    ts_ms: int
    order_group_id: str


@dataclass(slots=True)
class RfqLeg:
    side: str
    yes_settlement_value: float | None
    event_ticker: str
    market_ticker: str


@dataclass(slots=True)
class RfqCreatedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    rfq_id: str
    market_ticker: str
    event_ticker: str
    mve_collection_ticker: str
    rfq_batch_id: str
    creator_id: str
    created_ts_ns: int
    contracts: float | None
    target_cost: float | None
    allowed_leg_misses: int | None
    legs: list[RfqLeg]


@dataclass(slots=True)
class RfqDeletedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    rfq_id: str
    market_ticker: str
    event_ticker: str
    rfq_batch_id: str
    creator_id: str
    deleted_ts_ns: int
    contracts: float | None
    target_cost: float | None


@dataclass(slots=True)
class QuoteCreatedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    quote_id: str
    rfq_id: str
    market_ticker: str
    event_ticker: str
    quote_creator_id: str
    rfq_creator_id: str
    created_ts_ns: int
    yes_bid: float
    no_bid: float
    yes_contracts_offered: float | None
    no_contracts_offered: float | None
    rfq_target_cost: float | None
    subaccount: int | None


@dataclass(slots=True)
class QuoteAcceptedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    quote_id: str
    rfq_id: str
    market_ticker: str
    event_ticker: str
    quote_creator_id: str
    rfq_creator_id: str
    accepted_side: str | None
    contracts_accepted: float | None
    yes_bid: float
    no_bid: float
    yes_contracts_offered: float | None
    no_contracts_offered: float | None
    rfq_target_cost: float | None
    subaccount: int | None


@dataclass(slots=True)
class QuoteExecutedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    quote_id: str
    rfq_id: str
    order_id: str
    client_order_id: str
    market_ticker: str
    rfq_batch_id: str
    quote_creator_id: str
    rfq_creator_id: str
    executed_ts_ns: int
    subaccount: int | None


@dataclass(slots=True)
class RfqBatchItem:
    rfq_id: str
    market_ticker: str
    event_ticker: str
    mve_collection_ticker: str
    contracts: float | None
    target_cost: float | None
    leg_indices: list[int]


@dataclass(slots=True)
class RfqBatchCreatedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    rfq_batch_id: str
    creator_id: str
    created_ts_ns: int
    allowed_leg_misses: int | None
    legs: list[RfqLeg]
    rfqs: list[RfqBatchItem]


@dataclass(slots=True)
class RfqBatchDeletedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    rfq_batch_id: str
    creator_id: str
    deleted_ts_ns: int
    rfq_ids: list[str]


@dataclass(slots=True)
class BatchQuoteItem:
    quote_id: str
    rfq_id: str
    market_ticker: str
    event_ticker: str
    yes_bid: float
    no_bid: float
    yes_contracts_offered: float | None
    no_contracts_offered: float | None
    rfq_target_cost: float | None


@dataclass(slots=True)
class BatchQuoteCreatedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    batch_quote_id: str
    rfq_batch_id: str
    quote_creator_id: str
    created_ts_ns: int
    subaccount: int | None
    quotes: list[BatchQuoteItem]


@dataclass(slots=True)
class RfqBatchBestQuoteItem:
    rfq_id: str
    market_ticker: str
    event_ticker: str
    yes_bid: float | None
    no_bid: float | None
    contracts: float | None
    yes_contracts_offered: float | None
    no_contracts_offered: float | None
    rfq_target_cost: float | None


@dataclass(slots=True)
class RfqBatchBestQuotesEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    rfq_batch_id: str
    client_batch_id: str
    version: int
    updated_ts_ns: int
    yes_complete: bool
    no_complete: bool
    subaccount: int | None
    rfqs: list[RfqBatchBestQuoteItem]


@dataclass(slots=True)
class BatchQuoteAcceptedItem:
    quote_id: str
    rfq_id: str
    market_ticker: str
    event_ticker: str
    contracts_accepted: float | None
    yes_bid: float
    no_bid: float
    yes_contracts_offered: float | None
    no_contracts_offered: float | None
    rfq_target_cost: float | None


@dataclass(slots=True)
class BatchQuoteAcceptedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    batch_quote_id: str
    rfq_batch_id: str
    quote_creator_id: str
    rfq_creator_id: str
    accepted_side: str
    accepted_ts_ns: int
    subaccount: int | None
    quotes: list[BatchQuoteAcceptedItem]


@dataclass(slots=True)
class RfqBatchExecutedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    rfq_batch_id: str
    client_batch_id: str
    close_reason: str
    rfq_creator_id: str
    executed_ts_ns: int
    subaccount: int | None
    executed_rfq_ids: list[str]
    failed_rfq_ids: list[str]


@dataclass(slots=True)
class BatchQuoteExecutedEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    batch_quote_id: str
    rfq_batch_id: str
    close_reason: str
    rfq_creator_id: str
    executed_ts_ns: int
    subaccount: int | None
    executed_rfq_ids: list[str]
    failed_rfq_ids: list[str]


@dataclass(slots=True)
class IndexAverageWindow:
    value: float
    window_size: int
    window_start_ts_ms: int
    window_end_ts_exclusive: int


@dataclass(slots=True)
class CfBenchmarksEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    received_at_ms: int
    value_usd: float
    avg_60s: IndexAverageWindow
    last_60s_avg_15min: IndexAverageWindow | None
    index_id: str
    raw_data: str


@dataclass(slots=True)
class CfBenchmarks5HzEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    source_ts_ms: int
    received_at_ms: int
    value_usd: float
    index_id: str
    raw_data: str


@dataclass(slots=True)
class PythValueEvent:
    sid: int
    seq: int | None
    sending_ts_ms: int
    request_id: int | None
    source_ts_ms: int
    received_at_ms: int
    value_usd: float
    underlying_ticker: str


SBEEvent = (
    OrderbookSnapshot
    | OrderbookDelta
    | TradeEvent
    | TickerEvent
    | FillEvent
    | UserOrderEvent
    | MarketPositionEvent
    | OrderGroupUpdateEvent
    | RfqCreatedEvent
    | RfqDeletedEvent
    | QuoteCreatedEvent
    | QuoteAcceptedEvent
    | QuoteExecutedEvent
    | RfqBatchCreatedEvent
    | RfqBatchDeletedEvent
    | BatchQuoteCreatedEvent
    | RfqBatchBestQuotesEvent
    | BatchQuoteAcceptedEvent
    | RfqBatchExecutedEvent
    | BatchQuoteExecutedEvent
    | CfBenchmarksEvent
    | CfBenchmarks5HzEvent
    | PythValueEvent
)


def _opt_u64(raw: int) -> int | None:
    return None if raw == 0 else raw


def _opt_i64(raw: int) -> int | None:
    return None if raw == _INT64_NULL else raw


def _opt_present_i64(present: int, value: int) -> int | None:
    return value if _bool(present, "present") else None


def _opt_contracts(present: int, mantissa: int) -> float | None:
    return mantissa / 100.0 if _bool(present, "present") else None


def _opt_dollars(present: int, mantissa: int) -> float | None:
    return mantissa / 10000.0 if _bool(present, "present") else None


def _bool(raw: int, field: str) -> bool:
    if raw == 0:
        return False
    if raw == 1:
        return True
    raise SBEDecodeError(f"invalid boolean value {raw} for {field}")


def _enum(table: dict[int, str], raw: int, field: str) -> str:
    value = table.get(raw)
    if value is None:
        raise SBEDecodeError(f"invalid {field} enum value {raw}")
    return value


def _opt_enum(table: dict[int, str], raw: int, field: str) -> str | None:
    if raw == _UINT8_NULL:
        return None
    return _enum(table, raw, field)


def _uuid(raw: bytes) -> str:
    return str(UUID(bytes=raw))


def _ts_ns(seconds: int, nanoseconds: int) -> int:
    return seconds * 1_000_000_000 + nanoseconds


def _index_number(kind: int, bits: int) -> float:
    if kind == 0:
        return bits / 1e8
    if kind == 1:
        return -0.0
    if kind == 2:
        return _FLOAT64.unpack(_INT64.pack(bits))[0]
    raise SBEDecodeError(f"invalid indexNumberKind {kind}")


def _require_bytes(buf: memoryview, pos: int, needed: int, label: str) -> None:
    if pos + needed > len(buf):
        raise SBEDecodeError(
            f"truncated {label}: need {needed} bytes at offset {pos}, have {len(buf) - pos}"
        )


def _check_block(buf: memoryview, block_length: int, min_block: int, name: str) -> int:
    if block_length < min_block:
        raise SBEDecodeError(f"{name} blockLength {block_length} < expected {min_block}")
    _require_bytes(buf, 8, block_length, name)
    return 8 + block_length


def _read_group_header(buf: memoryview, pos: int, min_entry: int, name: str) -> tuple[int, int, int]:
    _require_bytes(buf, pos, _GROUP_HEADER.size, name)
    entry_len, count = _GROUP_HEADER.unpack_from(buf, pos)
    pos += _GROUP_HEADER.size
    if count > _MAX_VAR_LEN:
        raise SBEDecodeError(f"{name} numInGroup {count} exceeds {_MAX_VAR_LEN}")
    if entry_len < min_entry:
        raise SBEDecodeError(f"{name} entry blockLength {entry_len} < expected {min_entry}")
    if count * entry_len > len(buf) - pos:
        raise SBEDecodeError(f"truncated {name}: {count} entries of {entry_len} bytes")
    return entry_len, count, pos


def _read_utf8(buf: memoryview, pos: int, name: str, *, replace: bool = False) -> tuple[str, int]:
    _require_bytes(buf, pos, _UINT32.size, name)
    (length,) = _UINT32.unpack_from(buf, pos)
    pos += _UINT32.size
    if length > _MAX_VAR_LEN:
        raise SBEDecodeError(f"{name} length {length} exceeds {_MAX_VAR_LEN}")
    _require_bytes(buf, pos, length, name)
    raw = bytes(buf[pos : pos + length])
    try:
        text = raw.decode("utf-8", errors="replace" if replace else "strict")
    except UnicodeDecodeError as exc:
        raise SBEDecodeError(f"invalid UTF-8 in {name}") from exc
    return text, pos + length


def _read_levels(buf: memoryview, pos: int, name: str) -> tuple[list[tuple[float, float]], int]:
    entry_len, count, pos = _read_group_header(buf, pos, _S_LEVEL.size, name)
    levels: list[tuple[float, float]] = []
    for _ in range(count):
        price_cc, qty_cc = _S_LEVEL.unpack_from(buf, pos)
        levels.append((price_cc / 10000.0, qty_cc / 100.0))
        pos += entry_len
    return levels, pos


def _read_rfq_legs(buf: memoryview, pos: int, name: str) -> tuple[list[RfqLeg], int]:
    entry_len, count, pos = _read_group_header(buf, pos, _S_RFQ_LEG.size, name)
    legs: list[RfqLeg] = []
    for _ in range(count):
        side_raw, val_present, val_mantissa = _S_RFQ_LEG.unpack_from(buf, pos)
        pos += entry_len
        event_ticker, pos = _read_utf8(buf, pos, f"{name}.eventTicker")
        market_ticker, pos = _read_utf8(buf, pos, f"{name}.marketTicker")
        legs.append(
            RfqLeg(
                side=_enum(_MARKET_SIDE, side_raw, "marketSide"),
                yes_settlement_value=_opt_dollars(val_present, val_mantissa),
                event_ticker=event_ticker,
                market_ticker=market_ticker,
            )
        )
    return legs, pos


def _read_string_group(buf: memoryview, pos: int, name: str) -> tuple[list[str], int]:
    entry_len, count, pos = _read_group_header(buf, pos, 0, name)
    items: list[str] = []
    for _ in range(count):
        _require_bytes(buf, pos, entry_len, name)
        pos += entry_len
        text, pos = _read_utf8(buf, pos, name)
        items.append(text)
    return items, pos


def _decode_orderbook_snapshot(buf: memoryview, block_length: int) -> OrderbookSnapshot:
    pos = _check_block(buf, block_length, _S_SNAPSHOT.size, "OrderbookSnapshot")
    sid, seq, sending_ts_ms, request_id, clock, mid_present, mid_bytes = _S_SNAPSHOT.unpack_from(buf, 8)
    yes_levels, pos = _read_levels(buf, pos, "yesLevels")
    no_levels, pos = _read_levels(buf, pos, "noLevels")
    market_ticker, _ = _read_utf8(buf, pos, "marketTicker")
    return OrderbookSnapshot(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        clock=clock,
        market_id=_uuid(mid_bytes) if _bool(mid_present, "marketIdPresent") else None,
        market_ticker=market_ticker,
        yes_levels=yes_levels,
        no_levels=no_levels,
    )


def _decode_orderbook_delta(buf: memoryview, block_length: int) -> OrderbookDelta:
    pos = _check_block(buf, block_length, _S_DELTA.size, "OrderbookDelta")
    sid, seq, sending_ts_ms, request_id, clock, mid_bytes, price_cc, delta_cc, side_raw, updated_ts = (
        _S_DELTA.unpack_from(buf, 8)
    )
    market_ticker, _ = _read_utf8(buf, pos, "marketTicker")
    return OrderbookDelta(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        clock=clock,
        market_id=_uuid(mid_bytes),
        market_ticker=market_ticker,
        price=price_cc / 10000.0,
        delta=delta_cc / 100.0,
        side=_enum(_MARKET_SIDE, side_raw, "marketSide"),
        updated_ts_ms=_opt_i64(updated_ts),
    )


def _decode_owner_orderbook_delta(buf: memoryview, block_length: int) -> OrderbookDelta:
    pos = _check_block(buf, block_length, _S_OWNER_DELTA.size, "OwnerOrderbookDelta")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        clock,
        mid_bytes,
        price_cc,
        delta_cc,
        side_raw,
        updated_ts,
        subaccount,
    ) = _S_OWNER_DELTA.unpack_from(buf, 8)
    market_ticker, pos = _read_utf8(buf, pos, "marketTicker")
    client_order_id, _ = _read_utf8(buf, pos, "clientOrderId")
    return OrderbookDelta(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        clock=clock,
        market_id=_uuid(mid_bytes),
        market_ticker=market_ticker,
        price=price_cc / 10000.0,
        delta=delta_cc / 100.0,
        side=_enum(_MARKET_SIDE, side_raw, "marketSide"),
        updated_ts_ms=_opt_i64(updated_ts),
        subaccount=_opt_i64(subaccount),
        client_order_id=client_order_id,
    )


def _decode_trade(buf: memoryview, block_length: int) -> TradeEvent:
    pos = _check_block(buf, block_length, _S_TRADE.size, "Trade")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        count_cc,
        event_ts_ms,
        yes_price_cc,
        taker_side_raw,
        is_block_raw,
        trade_id_bytes,
    ) = _S_TRADE.unpack_from(buf, 8)
    market_ticker, _ = _read_utf8(buf, pos, "marketTicker")
    return TradeEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        market_ticker=market_ticker,
        count=count_cc / 100.0,
        event_ts_ms=event_ts_ms,
        yes_price=yes_price_cc / 10000.0,
        taker_side=_enum(_MARKET_SIDE, taker_side_raw, "marketSide"),
        is_block_trade=_bool(is_block_raw, "isBlockTrade"),
        trade_id=_uuid(trade_id_bytes),
    )


def _decode_ticker(buf: memoryview, block_length: int) -> TickerEvent:
    pos = _check_block(buf, block_length, _S_TICKER.size, "Ticker")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        mid_bytes,
        volume_cc,
        oi_cc,
        dollar_volume,
        dollar_oi,
        yes_bid_sz_cc,
        yes_ask_sz_cc,
        last_trade_sz_cc,
        event_ts_ms,
        price_cc,
        yes_bid_cc,
        yes_ask_cc,
    ) = _S_TICKER.unpack_from(buf, 8)
    market_ticker, _ = _read_utf8(buf, pos, "marketTicker")
    return TickerEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        market_id=_uuid(mid_bytes),
        market_ticker=market_ticker,
        price=price_cc / 10000.0,
        yes_bid=yes_bid_cc / 10000.0,
        yes_ask=yes_ask_cc / 10000.0,
        yes_bid_size=yes_bid_sz_cc / 100.0,
        yes_ask_size=yes_ask_sz_cc / 100.0,
        last_trade_size=last_trade_sz_cc / 100.0,
        volume=volume_cc / 100.0,
        open_interest=oi_cc / 100.0,
        dollar_volume=dollar_volume,
        dollar_open_interest=dollar_oi,
        event_ts_ms=event_ts_ms,
    )


def _decode_fill(buf: memoryview, block_length: int) -> FillEvent:
    pos = _check_block(buf, block_length, _S_FILL.size, "Fill")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        exchange_index,
        event_ts_ms,
        yes_price_cc,
        count_cc,
        fee_micro,
        post_pos_cc,
        is_taker_raw,
        side_raw,
        purchased_side_raw,
        action_raw,
        subaccount_present,
        subaccount_val,
        trade_id_bytes,
        order_id_bytes,
    ) = _S_FILL.unpack_from(buf, 8)
    market_ticker, pos = _read_utf8(buf, pos, "marketTicker")
    client_order_id, _ = _read_utf8(buf, pos, "clientOrderId")
    return FillEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        exchange_index=exchange_index,
        event_ts_ms=event_ts_ms,
        yes_price=yes_price_cc / 10000.0,
        count=count_cc / 100.0,
        fee_cost=fee_micro / 1e6,
        post_position=post_pos_cc / 100.0,
        is_taker=_bool(is_taker_raw, "isTaker"),
        side=_enum(_MARKET_SIDE, side_raw, "side"),
        purchased_side=_enum(_MARKET_SIDE, purchased_side_raw, "purchasedSide"),
        action=_enum(_FILL_ACTION, action_raw, "fillOrderAction"),
        subaccount=_opt_present_i64(subaccount_present, subaccount_val),
        trade_id=_uuid(trade_id_bytes),
        order_id=_uuid(order_id_bytes),
        market_ticker=market_ticker,
        client_order_id=client_order_id,
    )


def _decode_user_order(buf: memoryview, block_length: int) -> UserOrderEvent:
    pos = _check_block(buf, block_length, _S_USER_ORDER.size, "UserOrder")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        order_id_bytes,
        user_id_bytes,
        exchange_index,
        status_raw,
        side_raw,
        outcome_side_raw,
        yes_price_cc,
        fill_cc,
        remaining_cc,
        initial_cc,
        taker_fill_cost_micro,
        maker_fill_cost_micro,
        taker_fees_micro,
        maker_fees_micro,
        stp_raw,
        reason_raw,
        created_present,
        created_val,
        updated_present,
        updated_val,
        exp_present,
        exp_val,
        sub_present,
        sub_val,
    ) = _S_USER_ORDER.unpack_from(buf, 8)
    ticker, pos = _read_utf8(buf, pos, "ticker")
    client_order_id, pos = _read_utf8(buf, pos, "clientOrderId")
    order_group_id, _ = _read_utf8(buf, pos, "orderGroupId")
    return UserOrderEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        order_id=_uuid(order_id_bytes),
        user_id=_uuid(user_id_bytes),
        exchange_index=exchange_index,
        status=_enum(_USER_ORDER_STATUS, status_raw, "userOrderStatus"),
        side=_enum(_MARKET_SIDE, side_raw, "side"),
        outcome_side=_enum(_MARKET_SIDE, outcome_side_raw, "outcomeSide"),
        yes_price=yes_price_cc / 10000.0,
        fill_count=fill_cc / 100.0,
        remaining_count=remaining_cc / 100.0,
        initial_count=initial_cc / 100.0,
        taker_fill_cost=taker_fill_cost_micro / 1e6,
        maker_fill_cost=maker_fill_cost_micro / 1e6,
        taker_fees=taker_fees_micro / 1e6,
        maker_fees=maker_fees_micro / 1e6,
        self_trade_prevention_type=_opt_enum(_STP_TYPE, stp_raw, "orderSelfTradePrevention"),
        last_update_reason=_opt_enum(_ORDER_UPDATE_REASON, reason_raw, "orderUpdateReason"),
        created_ts_ms=_opt_present_i64(created_present, created_val),
        last_updated_ts_ms=_opt_present_i64(updated_present, updated_val),
        expiration_ts_ms=_opt_present_i64(exp_present, exp_val),
        subaccount=_opt_present_i64(sub_present, sub_val),
        market_ticker=ticker,
        client_order_id=client_order_id,
        order_group_id=order_group_id,
    )


def _decode_market_position(buf: memoryview, block_length: int) -> MarketPositionEvent:
    pos = _check_block(buf, block_length, _S_POSITION.size, "MarketPosition")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        user_id_bytes,
        position_cc,
        position_cost_micro,
        realized_pnl_micro,
        fees_paid_micro,
        position_fee_cost_micro,
        volume_cc,
        sub_present,
        sub_val,
    ) = _S_POSITION.unpack_from(buf, 8)
    market_ticker, _ = _read_utf8(buf, pos, "marketTicker")
    return MarketPositionEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        user_id=_uuid(user_id_bytes),
        market_ticker=market_ticker,
        position=position_cc / 100.0,
        position_cost=position_cost_micro / 1e6,
        realized_pnl=realized_pnl_micro / 1e6,
        fees_paid=fees_paid_micro / 1e6,
        position_fee_cost=position_fee_cost_micro / 1e6,
        volume=volume_cc / 100.0,
        subaccount=_opt_present_i64(sub_present, sub_val),
    )


def _decode_order_group_updates(buf: memoryview, block_length: int) -> OrderGroupUpdateEvent:
    pos = _check_block(buf, block_length, _S_ORDER_GROUP.size, "OrderGroupUpdates")
    sid, seq, sending_ts_ms, request_id, event_type_raw, limit_present, limit_cc, ts_ms = (
        _S_ORDER_GROUP.unpack_from(buf, 8)
    )
    order_group_id, _ = _read_utf8(buf, pos, "orderGroupId")
    return OrderGroupUpdateEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        event_type=_enum(_GROUP_UPDATE_KIND, event_type_raw, "groupUpdateKind"),
        contracts_limit=_opt_contracts(limit_present, limit_cc),
        ts_ms=ts_ms,
        order_group_id=order_group_id,
    )


def _decode_rfq_created(buf: memoryview, block_length: int) -> RfqCreatedEvent:
    pos = _check_block(buf, block_length, _S_RFQ_CREATED.size, "RfqCreated")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        creator_bytes,
        sec,
        nsec,
        contracts_present,
        contracts_val,
        cost_present,
        cost_val,
        leg_misses_raw,
    ) = _S_RFQ_CREATED.unpack_from(buf, 8)
    legs, pos = _read_rfq_legs(buf, pos, "mveSelectedLegs")
    rfq_id, pos = _read_utf8(buf, pos, "id")
    market_ticker, pos = _read_utf8(buf, pos, "marketTicker")
    event_ticker, pos = _read_utf8(buf, pos, "eventTicker")
    mve_collection_ticker, pos = _read_utf8(buf, pos, "mveCollectionTicker")
    rfq_batch_id, _ = _read_utf8(buf, pos, "rfqBatchId")
    return RfqCreatedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        rfq_id=rfq_id,
        market_ticker=market_ticker,
        event_ticker=event_ticker,
        mve_collection_ticker=mve_collection_ticker,
        rfq_batch_id=rfq_batch_id,
        creator_id=creator_bytes.hex(),
        created_ts_ns=_ts_ns(sec, nsec),
        contracts=_opt_contracts(contracts_present, contracts_val),
        target_cost=_opt_dollars(cost_present, cost_val),
        allowed_leg_misses=None if leg_misses_raw == _UINT8_NULL else leg_misses_raw,
        legs=legs,
    )


def _decode_rfq_deleted(buf: memoryview, block_length: int) -> RfqDeletedEvent:
    pos = _check_block(buf, block_length, _S_RFQ_DELETED.size, "RfqDeleted")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        creator_bytes,
        sec,
        nsec,
        contracts_present,
        contracts_val,
        cost_present,
        cost_val,
    ) = _S_RFQ_DELETED.unpack_from(buf, 8)
    rfq_id, pos = _read_utf8(buf, pos, "id")
    market_ticker, pos = _read_utf8(buf, pos, "marketTicker")
    event_ticker, pos = _read_utf8(buf, pos, "eventTicker")
    rfq_batch_id, _ = _read_utf8(buf, pos, "rfqBatchId")
    return RfqDeletedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        rfq_id=rfq_id,
        market_ticker=market_ticker,
        event_ticker=event_ticker,
        rfq_batch_id=rfq_batch_id,
        creator_id=creator_bytes.hex(),
        deleted_ts_ns=_ts_ns(sec, nsec),
        contracts=_opt_contracts(contracts_present, contracts_val),
        target_cost=_opt_dollars(cost_present, cost_val),
    )


def _decode_quote_created(buf: memoryview, block_length: int) -> QuoteCreatedEvent:
    pos = _check_block(buf, block_length, _S_QUOTE_CREATED.size, "QuoteCreated")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        quote_creator,
        rfq_creator,
        sec,
        nsec,
        yes_bid_cc,
        no_bid_cc,
        yes_off_p,
        yes_off_v,
        no_off_p,
        no_off_v,
        cost_p,
        cost_v,
        sub_p,
        sub_v,
    ) = _S_QUOTE_CREATED.unpack_from(buf, 8)
    quote_id, pos = _read_utf8(buf, pos, "quoteId")
    rfq_id, pos = _read_utf8(buf, pos, "rfqId")
    market_ticker, pos = _read_utf8(buf, pos, "marketTicker")
    event_ticker, _ = _read_utf8(buf, pos, "eventTicker")
    return QuoteCreatedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        quote_id=quote_id,
        rfq_id=rfq_id,
        market_ticker=market_ticker,
        event_ticker=event_ticker,
        quote_creator_id=quote_creator.hex(),
        rfq_creator_id=rfq_creator.hex(),
        created_ts_ns=_ts_ns(sec, nsec),
        yes_bid=yes_bid_cc / 10000.0,
        no_bid=no_bid_cc / 10000.0,
        yes_contracts_offered=_opt_contracts(yes_off_p, yes_off_v),
        no_contracts_offered=_opt_contracts(no_off_p, no_off_v),
        rfq_target_cost=_opt_dollars(cost_p, cost_v),
        subaccount=_opt_present_i64(sub_p, sub_v),
    )


def _decode_quote_accepted(buf: memoryview, block_length: int) -> QuoteAcceptedEvent:
    pos = _check_block(buf, block_length, _S_QUOTE_ACCEPTED.size, "QuoteAccepted")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        quote_creator,
        rfq_creator,
        accepted_side_raw,
        acc_p,
        acc_v,
        yes_bid_cc,
        no_bid_cc,
        yes_off_p,
        yes_off_v,
        no_off_p,
        no_off_v,
        cost_p,
        cost_v,
        sub_p,
        sub_v,
    ) = _S_QUOTE_ACCEPTED.unpack_from(buf, 8)
    quote_id, pos = _read_utf8(buf, pos, "quoteId")
    rfq_id, pos = _read_utf8(buf, pos, "rfqId")
    market_ticker, pos = _read_utf8(buf, pos, "marketTicker")
    event_ticker, _ = _read_utf8(buf, pos, "eventTicker")
    return QuoteAcceptedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        quote_id=quote_id,
        rfq_id=rfq_id,
        market_ticker=market_ticker,
        event_ticker=event_ticker,
        quote_creator_id=quote_creator.hex(),
        rfq_creator_id=rfq_creator.hex(),
        accepted_side=_opt_enum(_MARKET_SIDE, accepted_side_raw, "acceptedSide"),
        contracts_accepted=_opt_contracts(acc_p, acc_v),
        yes_bid=yes_bid_cc / 10000.0,
        no_bid=no_bid_cc / 10000.0,
        yes_contracts_offered=_opt_contracts(yes_off_p, yes_off_v),
        no_contracts_offered=_opt_contracts(no_off_p, no_off_v),
        rfq_target_cost=_opt_dollars(cost_p, cost_v),
        subaccount=_opt_present_i64(sub_p, sub_v),
    )


def _decode_quote_executed(buf: memoryview, block_length: int) -> QuoteExecutedEvent:
    pos = _check_block(buf, block_length, _S_QUOTE_EXECUTED.size, "QuoteExecuted")
    sid, seq, sending_ts_ms, request_id, quote_creator, rfq_creator, sec, nsec, sub_p, sub_v = (
        _S_QUOTE_EXECUTED.unpack_from(buf, 8)
    )
    quote_id, pos = _read_utf8(buf, pos, "quoteId")
    rfq_id, pos = _read_utf8(buf, pos, "rfqId")
    order_id, pos = _read_utf8(buf, pos, "orderId")
    client_order_id, pos = _read_utf8(buf, pos, "clientOrderId")
    market_ticker, pos = _read_utf8(buf, pos, "marketTicker")
    rfq_batch_id, _ = _read_utf8(buf, pos, "rfqBatchId")
    return QuoteExecutedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        quote_id=quote_id,
        rfq_id=rfq_id,
        order_id=order_id,
        client_order_id=client_order_id,
        market_ticker=market_ticker,
        rfq_batch_id=rfq_batch_id,
        quote_creator_id=quote_creator.hex(),
        rfq_creator_id=rfq_creator.hex(),
        executed_ts_ns=_ts_ns(sec, nsec),
        subaccount=_opt_present_i64(sub_p, sub_v),
    )


def _decode_rfq_batch_created(buf: memoryview, block_length: int) -> RfqBatchCreatedEvent:
    pos = _check_block(buf, block_length, _S_RFQ_BATCH_CREATED.size, "RfqBatchCreated")
    sid, seq, sending_ts_ms, request_id, creator_bytes, sec, nsec, leg_misses_raw = (
        _S_RFQ_BATCH_CREATED.unpack_from(buf, 8)
    )
    legs, pos = _read_rfq_legs(buf, pos, "legs")
    entry_len, count, pos = _read_group_header(buf, pos, _S_RFQ_BATCH_ITEM.size, "rfqs")
    rfqs: list[RfqBatchItem] = []
    for _ in range(count):
        c_p, c_v, cost_p, cost_v = _S_RFQ_BATCH_ITEM.unpack_from(buf, pos)
        pos += entry_len
        idx_len, idx_count, pos = _read_group_header(buf, pos, _INT64.size, "legIndices")
        leg_indices: list[int] = []
        for _ in range(idx_count):
            (idx,) = _INT64.unpack_from(buf, pos)
            leg_indices.append(idx)
            pos += idx_len
        rfq_id, pos = _read_utf8(buf, pos, "rfqs.id")
        market_ticker, pos = _read_utf8(buf, pos, "rfqs.marketTicker")
        event_ticker, pos = _read_utf8(buf, pos, "rfqs.eventTicker")
        mve_collection_ticker, pos = _read_utf8(buf, pos, "rfqs.mveCollectionTicker")
        rfqs.append(
            RfqBatchItem(
                rfq_id=rfq_id,
                market_ticker=market_ticker,
                event_ticker=event_ticker,
                mve_collection_ticker=mve_collection_ticker,
                contracts=_opt_contracts(c_p, c_v),
                target_cost=_opt_dollars(cost_p, cost_v),
                leg_indices=leg_indices,
            )
        )
    batch_id, _ = _read_utf8(buf, pos, "id")
    return RfqBatchCreatedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        rfq_batch_id=batch_id,
        creator_id=creator_bytes.hex(),
        created_ts_ns=_ts_ns(sec, nsec),
        allowed_leg_misses=None if leg_misses_raw == _UINT8_NULL else leg_misses_raw,
        legs=legs,
        rfqs=rfqs,
    )


def _decode_rfq_batch_deleted(buf: memoryview, block_length: int) -> RfqBatchDeletedEvent:
    pos = _check_block(buf, block_length, _S_RFQ_BATCH_DELETED.size, "RfqBatchDeleted")
    sid, seq, sending_ts_ms, request_id, creator_bytes, sec, nsec = _S_RFQ_BATCH_DELETED.unpack_from(buf, 8)
    rfq_ids, pos = _read_string_group(buf, pos, "rfqIds")
    batch_id, _ = _read_utf8(buf, pos, "id")
    return RfqBatchDeletedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        rfq_batch_id=batch_id,
        creator_id=creator_bytes.hex(),
        deleted_ts_ns=_ts_ns(sec, nsec),
        rfq_ids=rfq_ids,
    )


def _decode_batch_quote_created(buf: memoryview, block_length: int) -> BatchQuoteCreatedEvent:
    pos = _check_block(buf, block_length, _S_BATCH_QUOTE_CREATED.size, "BatchQuoteCreated")
    sid, seq, sending_ts_ms, request_id, creator_bytes, sec, nsec, sub_p, sub_v = (
        _S_BATCH_QUOTE_CREATED.unpack_from(buf, 8)
    )
    entry_len, count, pos = _read_group_header(buf, pos, _S_BATCH_QUOTE_ITEM.size, "quotes")
    quotes: list[BatchQuoteItem] = []
    for _ in range(count):
        yes_bid_cc, no_bid_cc, yes_off_p, yes_off_v, no_off_p, no_off_v, cost_p, cost_v = (
            _S_BATCH_QUOTE_ITEM.unpack_from(buf, pos)
        )
        pos += entry_len
        quote_id, pos = _read_utf8(buf, pos, "quotes.quoteId")
        rfq_id, pos = _read_utf8(buf, pos, "quotes.rfqId")
        market_ticker, pos = _read_utf8(buf, pos, "quotes.marketTicker")
        event_ticker, pos = _read_utf8(buf, pos, "quotes.eventTicker")
        quotes.append(
            BatchQuoteItem(
                quote_id=quote_id,
                rfq_id=rfq_id,
                market_ticker=market_ticker,
                event_ticker=event_ticker,
                yes_bid=yes_bid_cc / 10000.0,
                no_bid=no_bid_cc / 10000.0,
                yes_contracts_offered=_opt_contracts(yes_off_p, yes_off_v),
                no_contracts_offered=_opt_contracts(no_off_p, no_off_v),
                rfq_target_cost=_opt_dollars(cost_p, cost_v),
            )
        )
    batch_quote_id, pos = _read_utf8(buf, pos, "batchQuoteId")
    rfq_batch_id, _ = _read_utf8(buf, pos, "rfqBatchId")
    return BatchQuoteCreatedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        batch_quote_id=batch_quote_id,
        rfq_batch_id=rfq_batch_id,
        quote_creator_id=creator_bytes.hex(),
        created_ts_ns=_ts_ns(sec, nsec),
        subaccount=_opt_present_i64(sub_p, sub_v),
        quotes=quotes,
    )


def _decode_rfq_batch_best_quotes(buf: memoryview, block_length: int) -> RfqBatchBestQuotesEvent:
    pos = _check_block(buf, block_length, _S_RFQ_BATCH_BEST_QUOTES.size, "RfqBatchBestQuotes")
    sid, seq, sending_ts_ms, request_id, version, sec, nsec, yes_complete, no_complete, sub_p, sub_v = (
        _S_RFQ_BATCH_BEST_QUOTES.unpack_from(buf, 8)
    )
    entry_len, count, pos = _read_group_header(buf, pos, _S_RFQ_BATCH_BEST_ITEM.size, "rfqs")
    rfqs: list[RfqBatchBestQuoteItem] = []
    for _ in range(count):
        yb_p, yb_v, nb_p, nb_v, c_p, c_v, yo_p, yo_v, no_p, no_v, cost_p, cost_v = (
            _S_RFQ_BATCH_BEST_ITEM.unpack_from(buf, pos)
        )
        pos += entry_len
        rfq_id, pos = _read_utf8(buf, pos, "rfqs.rfqId")
        market_ticker, pos = _read_utf8(buf, pos, "rfqs.marketTicker")
        event_ticker, pos = _read_utf8(buf, pos, "rfqs.eventTicker")
        rfqs.append(
            RfqBatchBestQuoteItem(
                rfq_id=rfq_id,
                market_ticker=market_ticker,
                event_ticker=event_ticker,
                yes_bid=_opt_dollars(yb_p, yb_v),
                no_bid=_opt_dollars(nb_p, nb_v),
                contracts=_opt_contracts(c_p, c_v),
                yes_contracts_offered=_opt_contracts(yo_p, yo_v),
                no_contracts_offered=_opt_contracts(no_p, no_v),
                rfq_target_cost=_opt_dollars(cost_p, cost_v),
            )
        )
    rfq_batch_id, pos = _read_utf8(buf, pos, "rfqBatchId")
    client_batch_id, _ = _read_utf8(buf, pos, "clientBatchId")
    return RfqBatchBestQuotesEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        rfq_batch_id=rfq_batch_id,
        client_batch_id=client_batch_id,
        version=version,
        updated_ts_ns=_ts_ns(sec, nsec),
        yes_complete=_bool(yes_complete, "yesComplete"),
        no_complete=_bool(no_complete, "noComplete"),
        subaccount=_opt_present_i64(sub_p, sub_v),
        rfqs=rfqs,
    )


def _decode_batch_quote_accepted(buf: memoryview, block_length: int) -> BatchQuoteAcceptedEvent:
    pos = _check_block(buf, block_length, _S_BATCH_QUOTE_ACCEPTED.size, "BatchQuoteAccepted")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        quote_creator,
        rfq_creator,
        accepted_side_raw,
        sec,
        nsec,
        sub_p,
        sub_v,
    ) = _S_BATCH_QUOTE_ACCEPTED.unpack_from(buf, 8)
    entry_len, count, pos = _read_group_header(buf, pos, _S_BATCH_QUOTE_ACCEPTED_ITEM.size, "quotes")
    quotes: list[BatchQuoteAcceptedItem] = []
    for _ in range(count):
        acc_p, acc_v, yes_bid_cc, no_bid_cc, yo_p, yo_v, no_p, no_v, cost_p, cost_v = (
            _S_BATCH_QUOTE_ACCEPTED_ITEM.unpack_from(buf, pos)
        )
        pos += entry_len
        quote_id, pos = _read_utf8(buf, pos, "quotes.quoteId")
        rfq_id, pos = _read_utf8(buf, pos, "quotes.rfqId")
        market_ticker, pos = _read_utf8(buf, pos, "quotes.marketTicker")
        event_ticker, pos = _read_utf8(buf, pos, "quotes.eventTicker")
        quotes.append(
            BatchQuoteAcceptedItem(
                quote_id=quote_id,
                rfq_id=rfq_id,
                market_ticker=market_ticker,
                event_ticker=event_ticker,
                contracts_accepted=_opt_contracts(acc_p, acc_v),
                yes_bid=yes_bid_cc / 10000.0,
                no_bid=no_bid_cc / 10000.0,
                yes_contracts_offered=_opt_contracts(yo_p, yo_v),
                no_contracts_offered=_opt_contracts(no_p, no_v),
                rfq_target_cost=_opt_dollars(cost_p, cost_v),
            )
        )
    batch_quote_id, pos = _read_utf8(buf, pos, "batchQuoteId")
    rfq_batch_id, _ = _read_utf8(buf, pos, "rfqBatchId")
    return BatchQuoteAcceptedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        batch_quote_id=batch_quote_id,
        rfq_batch_id=rfq_batch_id,
        quote_creator_id=quote_creator.hex(),
        rfq_creator_id=rfq_creator.hex(),
        accepted_side=_enum(_MARKET_SIDE, accepted_side_raw, "acceptedSide"),
        accepted_ts_ns=_ts_ns(sec, nsec),
        subaccount=_opt_present_i64(sub_p, sub_v),
        quotes=quotes,
    )


def _decode_rfq_batch_executed(buf: memoryview, block_length: int) -> RfqBatchExecutedEvent:
    pos = _check_block(buf, block_length, _S_RFQ_BATCH_EXECUTED.size, "RfqBatchExecuted")
    sid, seq, sending_ts_ms, request_id, creator_bytes, sec, nsec, sub_p, sub_v = (
        _S_RFQ_BATCH_EXECUTED.unpack_from(buf, 8)
    )
    executed_ids, pos = _read_string_group(buf, pos, "executedRfqIds")
    failed_ids, pos = _read_string_group(buf, pos, "failedRfqIds")
    rfq_batch_id, pos = _read_utf8(buf, pos, "rfqBatchId")
    client_batch_id, pos = _read_utf8(buf, pos, "clientBatchId")
    close_reason, _ = _read_utf8(buf, pos, "closeReason")
    return RfqBatchExecutedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        rfq_batch_id=rfq_batch_id,
        client_batch_id=client_batch_id,
        close_reason=close_reason,
        rfq_creator_id=creator_bytes.hex(),
        executed_ts_ns=_ts_ns(sec, nsec),
        subaccount=_opt_present_i64(sub_p, sub_v),
        executed_rfq_ids=executed_ids,
        failed_rfq_ids=failed_ids,
    )


def _decode_batch_quote_executed(buf: memoryview, block_length: int) -> BatchQuoteExecutedEvent:
    pos = _check_block(buf, block_length, _S_RFQ_BATCH_EXECUTED.size, "BatchQuoteExecuted")
    sid, seq, sending_ts_ms, request_id, creator_bytes, sec, nsec, sub_p, sub_v = (
        _S_RFQ_BATCH_EXECUTED.unpack_from(buf, 8)
    )
    executed_ids, pos = _read_string_group(buf, pos, "executedRfqIds")
    failed_ids, pos = _read_string_group(buf, pos, "failedRfqIds")
    batch_quote_id, pos = _read_utf8(buf, pos, "batchQuoteId")
    rfq_batch_id, pos = _read_utf8(buf, pos, "rfqBatchId")
    close_reason, _ = _read_utf8(buf, pos, "closeReason")
    return BatchQuoteExecutedEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        batch_quote_id=batch_quote_id,
        rfq_batch_id=rfq_batch_id,
        close_reason=close_reason,
        rfq_creator_id=creator_bytes.hex(),
        executed_ts_ns=_ts_ns(sec, nsec),
        subaccount=_opt_present_i64(sub_p, sub_v),
        executed_rfq_ids=executed_ids,
        failed_rfq_ids=failed_ids,
    )


def _decode_cf_benchmarks_value(buf: memoryview, block_length: int) -> CfBenchmarksEvent:
    pos = _check_block(buf, block_length, _S_CF_VALUE.size, "CfBenchmarksValue")
    (
        sid,
        seq,
        sending_ts_ms,
        request_id,
        received_at_ms,
        val_kind,
        val_bits,
        avg_kind,
        avg_bits,
        avg_size,
        avg_start,
        avg_end,
    ) = _S_CF_VALUE.unpack_from(buf, 8)
    entry_len, count, pos = _read_group_header(buf, pos, _S_INDEX_WINDOW.size, "last60sWindowedAverage15min")
    last_60s_avg_15min: IndexAverageWindow | None = None
    for idx in range(count):
        w_kind, w_bits, w_size, w_start, w_end = _S_INDEX_WINDOW.unpack_from(buf, pos)
        pos += entry_len
        if idx == 0:
            last_60s_avg_15min = IndexAverageWindow(
                value=_index_number(w_kind, w_bits),
                window_size=w_size,
                window_start_ts_ms=w_start,
                window_end_ts_exclusive=w_end,
            )
    index_id, pos = _read_utf8(buf, pos, "indexId")
    raw_data, _ = _read_utf8(buf, pos, "rawData", replace=True)
    return CfBenchmarksEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        received_at_ms=received_at_ms,
        value_usd=_index_number(val_kind, val_bits),
        avg_60s=IndexAverageWindow(
            value=_index_number(avg_kind, avg_bits),
            window_size=avg_size,
            window_start_ts_ms=avg_start,
            window_end_ts_exclusive=avg_end,
        ),
        last_60s_avg_15min=last_60s_avg_15min,
        index_id=index_id,
        raw_data=raw_data,
    )


def _decode_cf_benchmarks_5hz(buf: memoryview, block_length: int) -> CfBenchmarks5HzEvent:
    pos = _check_block(buf, block_length, _S_INDEX_TICK.size, "CfBenchmarksValue5Hz")
    sid, seq, sending_ts_ms, request_id, source_ts_ms, received_at_ms, val_kind, val_bits = (
        _S_INDEX_TICK.unpack_from(buf, 8)
    )
    index_id, pos = _read_utf8(buf, pos, "indexId")
    raw_data, _ = _read_utf8(buf, pos, "rawData", replace=True)
    return CfBenchmarks5HzEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        source_ts_ms=source_ts_ms,
        received_at_ms=received_at_ms,
        value_usd=_index_number(val_kind, val_bits),
        index_id=index_id,
        raw_data=raw_data,
    )


def _decode_pyth_value(buf: memoryview, block_length: int) -> PythValueEvent:
    pos = _check_block(buf, block_length, _S_INDEX_TICK.size, "PythValue")
    sid, seq, sending_ts_ms, request_id, source_ts_ms, received_at_ms, val_kind, val_bits = (
        _S_INDEX_TICK.unpack_from(buf, 8)
    )
    underlying_ticker, _ = _read_utf8(buf, pos, "underlyingTicker")
    return PythValueEvent(
        sid=sid,
        seq=_opt_u64(seq),
        sending_ts_ms=sending_ts_ms,
        request_id=_opt_u64(request_id),
        source_ts_ms=source_ts_ms,
        received_at_ms=received_at_ms,
        value_usd=_index_number(val_kind, val_bits),
        underlying_ticker=underlying_ticker,
    )


_DECODERS: dict[int, Callable[[memoryview, int], SBEEvent]] = {
    1: _decode_orderbook_snapshot,
    2: _decode_orderbook_delta,
    3: _decode_owner_orderbook_delta,
    4: _decode_trade,
    5: _decode_ticker,
    6: _decode_fill,
    7: _decode_user_order,
    8: _decode_market_position,
    9: _decode_order_group_updates,
    16: _decode_rfq_created,
    17: _decode_rfq_deleted,
    18: _decode_quote_created,
    19: _decode_quote_accepted,
    20: _decode_quote_executed,
    21: _decode_rfq_batch_created,
    22: _decode_rfq_batch_deleted,
    23: _decode_batch_quote_created,
    24: _decode_rfq_batch_best_quotes,
    25: _decode_batch_quote_accepted,
    26: _decode_rfq_batch_executed,
    27: _decode_batch_quote_executed,
    32: _decode_cf_benchmarks_value,
    33: _decode_cf_benchmarks_5hz,
    34: _decode_pyth_value,
}


def decode_sbe(payload: bytes | bytearray | memoryview) -> SBEEvent:
    buf = memoryview(payload)
    if len(buf) < _MSG_HEADER.size:
        raise SBEDecodeError(f"truncated SBE header: need 8 bytes, have {len(buf)}")
    block_length, template_id, schema_id, version = _MSG_HEADER.unpack_from(buf, 0)
    if schema_id != SCHEMA_ID or version != SCHEMA_VERSION:
        raise SBEDecodeError(
            f"unsupported SBE schemaId={schema_id} version={version} (expected {SCHEMA_ID}/{SCHEMA_VERSION})"
        )
    decoder = _DECODERS.get(template_id)
    if decoder is None:
        raise SBEDecodeError(f"unknown SBE templateId={template_id}")
    return decoder(buf, block_length)
