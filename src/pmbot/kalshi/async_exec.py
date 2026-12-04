from __future__ import annotations

import asyncio
import base64
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Sequence

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .client import API_PREFIX, DEMO, PROD, RETRY_STATUS, KalshiError

ADVANCED_WRITE_REFILL_PER_SEC = 300.0
ADVANCED_WRITE_CAPACITY = 900.0
DEFAULT_TOKENS_PER_WRITE = 10.0
DEFAULT_BATCH_CANCEL_COST_PER_ORDER = 2.0
DEFAULT_MAX_ORDERS_PER_HOUR = 90
DEFAULT_MAX_BATCH_CREATE = 20
DEFAULT_MAX_BATCH_CANCEL = 50
HOUR_SECONDS = 3600.0

BookSide = Literal["bid", "ask"]


class OrderRateLimitError(RuntimeError):
    def __init__(self, used: int, requested: int, limit: int):
        super().__init__(f"hourly order guardrail reached: {used} + {requested} > {limit}")
        self.used = used
        self.requested = requested
        self.limit = limit


@dataclass(frozen=True)
class OrderRequest:
    ticker: str
    side: BookSide
    count: float
    price: float
    client_order_id: str
    post_only: bool = True
    expiration_ts: int | None = None
    order_group_id: str | None = None
    subaccount: int | None = None
    time_in_force: str = "good_till_canceled"
    self_trade_prevention_type: str = "taker_at_cross"
    cancel_order_on_pause: bool = True
    reduce_only: bool = False
    exchange_index: int | None = None

    def __post_init__(self) -> None:
        if self.side not in ("bid", "ask"):
            raise ValueError(f"side must be 'bid' or 'ask', got {self.side!r}")
        if not (0.0 < self.price < 1.0):
            raise ValueError(f"price must be strictly between 0 and 1, got {self.price}")
        if self.count <= 0.0:
            raise ValueError(f"count must be positive, got {self.count}")
        if self.reduce_only and self.time_in_force != "immediate_or_cancel":
            raise ValueError("reduce_only is only valid with immediate_or_cancel orders")

    @classmethod
    def from_outcome_side(
        cls,
        ticker: str,
        outcome_side: Literal["yes", "no"],
        count: float,
        price: float,
        client_order_id: str,
        **kwargs: Any,
    ) -> "OrderRequest":
        if outcome_side == "yes":
            book_side: BookSide = "bid"
            yes_price = round(price, 4)
        elif outcome_side == "no":
            book_side = "ask"
            yes_price = round(1.0 - price, 4)
        else:
            raise ValueError(f"outcome_side must be 'yes' or 'no', got {outcome_side!r}")
        return cls(
            ticker=ticker,
            side=book_side,
            count=count,
            price=yes_price,
            client_order_id=client_order_id,
            **kwargs,
        )

    def to_payload(
        self,
        *,
        default_order_group_id: str | None = None,
        default_subaccount: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "ticker": self.ticker,
            "side": self.side,
            "count": f"{self.count:.2f}",
            "price": f"{self.price:.4f}",
            "client_order_id": self.client_order_id,
            "time_in_force": self.time_in_force,
            "self_trade_prevention_type": self.self_trade_prevention_type,
            "post_only": self.post_only,
            "cancel_order_on_pause": self.cancel_order_on_pause,
            "reduce_only": self.reduce_only,
        }
        if self.expiration_ts is not None:
            body["expiration_time"] = int(self.expiration_ts)
        gid = self.order_group_id if self.order_group_id is not None else default_order_group_id
        if gid:
            body["order_group_id"] = gid
        sub = self.subaccount if self.subaccount is not None else default_subaccount
        if sub is not None:
            body["subaccount"] = sub
        if self.exchange_index is not None:
            body["exchange_index"] = self.exchange_index
        return body


@dataclass(frozen=True)
class BatchCancelItem:
    order_id: str | None = None
    market_ticker: str | None = None
    client_order_id: str | None = None
    subaccount: int | None = None
    exchange_index: int | None = None

    def __post_init__(self) -> None:
        if not self.order_id and not self.client_order_id:
            raise ValueError("BatchCancelItem requires order_id or client_order_id")

    def to_payload(self, *, default_subaccount: int | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {}
        if self.order_id:
            entry["order_id"] = self.order_id
        if self.client_order_id:
            entry["client_order_id"] = self.client_order_id
        if self.market_ticker:
            entry["market_ticker"] = self.market_ticker
        sub = self.subaccount if self.subaccount is not None else default_subaccount
        if sub is not None:
            entry["subaccount"] = sub
        if self.exchange_index is not None:
            entry["exchange_index"] = self.exchange_index
        return entry


class WriteTokenBucket:
    def __init__(
        self,
        refill_per_sec: float = ADVANCED_WRITE_REFILL_PER_SEC,
        capacity: float = ADVANCED_WRITE_CAPACITY,
        tokens_per_write: float = DEFAULT_TOKENS_PER_WRITE,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if refill_per_sec <= 0.0 or capacity <= 0.0 or tokens_per_write <= 0.0:
            raise ValueError("token bucket parameters must be positive")
        self.refill_per_sec = refill_per_sec
        self.capacity = capacity
        self.tokens_per_write = tokens_per_write
        self._clock = clock
        self._sleeper = sleeper
        self._tokens = capacity
        self._last_ts = clock()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now_ts = self._clock()
        elapsed = max(0.0, now_ts - self._last_ts)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)
        self._last_ts = now_ts

    def available(self) -> float:
        self._refill()
        return self._tokens

    def try_acquire(self, cost: float | None = None) -> bool:
        needed = self.tokens_per_write if cost is None else cost
        if needed <= 0.0:
            return True
        if needed > self.capacity:
            raise ValueError(f"requested {needed} tokens exceeds capacity {self.capacity}")
        self._refill()
        if self._tokens + 1e-12 >= needed:
            self._tokens = max(0.0, self._tokens - needed)
            return True
        return False

    async def acquire(self, cost: float | None = None) -> float:
        needed = self.tokens_per_write if cost is None else cost
        if needed <= 0.0:
            return 0.0
        if needed > self.capacity:
            raise ValueError(f"requested {needed} tokens exceeds capacity {self.capacity}")
        waited = 0.0
        async with self._lock:
            while True:
                self._refill()
                if self._tokens + 1e-12 >= needed:
                    self._tokens = max(0.0, self._tokens - needed)
                    return waited
                delay = (needed - self._tokens) / self.refill_per_sec
                await self._sleeper(delay)
                waited += delay


class HourlyOrderLimiter:
    def __init__(
        self,
        max_orders_per_hour: int = DEFAULT_MAX_ORDERS_PER_HOUR,
        *,
        wall_clock: Callable[[], float] = time.time,
    ):
        if max_orders_per_hour < 1:
            raise ValueError("max_orders_per_hour must be >= 1")
        self.max_orders_per_hour = max_orders_per_hour
        self._clock = wall_clock
        self._timestamps: deque[float] = deque()

    def _prune(self, now_ts: float) -> None:
        cutoff = now_ts - HOUR_SECONDS
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def used(self) -> int:
        self._prune(self._clock())
        return len(self._timestamps)

    def remaining(self) -> int:
        return max(0, self.max_orders_per_hour - self.used())

    def check_and_record(self, count: int = 1) -> None:
        if count <= 0:
            return
        now_ts = self._clock()
        self._prune(now_ts)
        if len(self._timestamps) + count > self.max_orders_per_hour:
            raise OrderRateLimitError(len(self._timestamps), count, self.max_orders_per_hour)
        for _ in range(count):
            self._timestamps.append(now_ts)


class AsyncKalshiExecutor:
    def __init__(
        self,
        base_url: str = PROD,
        key_id: str | None = None,
        private_key_pem: bytes | None = None,
        *,
        subaccount: int | None = None,
        order_group_id: str | None = None,
        timeout: float = 10.0,
        token_bucket: WriteTokenBucket | None = None,
        hourly_limiter: HourlyOrderLimiter | None = None,
        max_orders_per_hour: int = DEFAULT_MAX_ORDERS_PER_HOUR,
        tokens_per_write: float = DEFAULT_TOKENS_PER_WRITE,
        batch_cancel_cost_per_order: float = DEFAULT_BATCH_CANCEL_COST_PER_ORDER,
        max_batch_create: int = DEFAULT_MAX_BATCH_CREATE,
        max_batch_cancel: int = DEFAULT_MAX_BATCH_CANCEL,
        max_cancel_retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
        wall_clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self.key_id = key_id
        self.subaccount = subaccount
        self.order_group_id = order_group_id
        self._key = (
            serialization.load_pem_private_key(private_key_pem, password=None)
            if private_key_pem
            else None
        )
        self.tokens_per_write = tokens_per_write
        self.batch_cancel_cost_per_order = batch_cancel_cost_per_order
        self.max_batch_create = max_batch_create
        self.max_batch_cancel = max_batch_cancel
        self.max_cancel_retries = max_cancel_retries
        self._wall_clock = wall_clock
        self._sleeper = sleeper
        self.bucket = token_bucket or WriteTokenBucket(
            refill_per_sec=ADVANCED_WRITE_REFILL_PER_SEC,
            capacity=ADVANCED_WRITE_CAPACITY,
            tokens_per_write=tokens_per_write,
            sleeper=sleeper,
        )
        self.hourly_limiter = hourly_limiter or HourlyOrderLimiter(
            max_orders_per_hour=max_orders_per_hour,
            wall_clock=wall_clock,
        )
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "pmbot-async/0.2"},
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )

    @classmethod
    def from_key_file(cls, base_url: str, key_id: str, key_path: str | Path, **kw: Any) -> "AsyncKalshiExecutor":
        return cls(base_url, key_id, Path(key_path).read_bytes(), **kw)

    @property
    def authenticated(self) -> bool:
        return bool(self.key_id and self._key)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncKalshiExecutor":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    def sign(self, timestamp_ms: str, method: str, path: str) -> str:
        if not self._key:
            raise ValueError("signing requires a loaded private key")
        message = f"{timestamp_ms}{method.upper()}{path.split('?')[0]}".encode()
        if isinstance(self._key, Ed25519PrivateKey):
            sig = self._key.sign(message)
        else:
            sig = self._key.sign(
                message,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        return base64.b64encode(sig).decode()

    def _auth_headers(self, method: str, full_path: str) -> dict[str, str]:
        if not self.authenticated:
            raise ValueError("AsyncKalshiExecutor requires key_id and private key")
        ts = str(int(self._wall_clock() * 1000))
        return {
            "KALSHI-ACCESS-KEY": self.key_id or "",
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": self.sign(ts, method, full_path),
        }

    async def _write_request(
        self,
        method: str,
        path: str,
        *,
        token_cost: float,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry: bool = False,
        ignore_not_found: bool = False,
    ) -> Any:
        full = API_PREFIX + path
        clean_params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        if json_body is None and method in ("POST", "PUT"):
            json_body = {}
        attempts = self.max_cancel_retries if retry else 1
        for attempt in range(attempts):
            await self.bucket.acquire(token_cost)
            headers = self._auth_headers(method, full)
            try:
                response = await self._http.request(
                    method,
                    full,
                    params=clean_params or None,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TransportError:
                if attempt == attempts - 1:
                    raise
                await self._sleeper(min(0.1 * 2**attempt, 2.0))
                continue
            if response.status_code == 404 and ignore_not_found:
                return None
            if response.status_code in RETRY_STATUS and attempt < attempts - 1:
                await self._sleeper(min(0.2 * 2**attempt, 5.0))
                continue
            if response.status_code >= 400:
                raise KalshiError(response.status_code, response.text, path)
            return response.json() if response.content else None
        raise KalshiError(0, "retries exhausted", path)

    async def create_order(self, order: OrderRequest) -> dict[str, Any]:
        self.hourly_limiter.check_and_record(1)
        payload = order.to_payload(
            default_order_group_id=self.order_group_id,
            default_subaccount=self.subaccount,
        )
        return await self._write_request(
            "POST",
            "/portfolio/events/orders",
            token_cost=self.tokens_per_write,
            json_body=payload,
            retry=False,
        )

    async def batch_create_orders(self, orders: Sequence[OrderRequest]) -> list[dict[str, Any]]:
        if not orders:
            return []
        self.hourly_limiter.check_and_record(len(orders))
        max_per_chunk = max(
            1,
            min(self.max_batch_create, int(self.bucket.capacity // self.tokens_per_write)),
        )
        responses: list[dict[str, Any]] = []
        for idx in range(0, len(orders), max_per_chunk):
            chunk = orders[idx : idx + max_per_chunk]
            body = {
                "orders": [
                    item.to_payload(
                        default_order_group_id=self.order_group_id,
                        default_subaccount=self.subaccount,
                    )
                    for item in chunk
                ]
            }
            resp = await self._write_request(
                "POST",
                "/portfolio/events/orders/batched",
                token_cost=self.tokens_per_write * len(chunk),
                json_body=body,
                retry=False,
            )
            if isinstance(resp, dict):
                responses.append(resp)
        return responses

    async def cancel_order(self, order_id: str, *, ignore_not_found: bool = False) -> Any:
        return await self._write_request(
            "DELETE",
            f"/portfolio/events/orders/{order_id}",
            token_cost=self.tokens_per_write,
            retry=True,
            ignore_not_found=ignore_not_found,
        )

    async def batch_cancel_orders(self, items: Sequence[BatchCancelItem | str]) -> list[dict[str, Any]]:
        if not items:
            return []
        normalized = [
            item if isinstance(item, BatchCancelItem) else BatchCancelItem(order_id=item)
            for item in items
        ]
        max_per_chunk = max(
            1,
            min(
                self.max_batch_cancel,
                int(self.bucket.capacity // self.batch_cancel_cost_per_order),
            ),
        )
        responses: list[dict[str, Any]] = []
        for idx in range(0, len(normalized), max_per_chunk):
            chunk = normalized[idx : idx + max_per_chunk]
            body = {
                "orders": [
                    item.to_payload(default_subaccount=self.subaccount)
                    for item in chunk
                ]
            }
            resp = await self._write_request(
                "DELETE",
                "/portfolio/events/orders/batched",
                token_cost=self.batch_cancel_cost_per_order * len(chunk),
                json_body=body,
                retry=True,
            )
            if isinstance(resp, dict):
                responses.append(resp)
        return responses

    async def cancel_all(self, subaccount: int | None = None) -> Any:
        sub = self.subaccount if subaccount is None else subaccount
        return await self._write_request(
            "DELETE",
            "/portfolio/events/orders",
            token_cost=self.tokens_per_write,
            params={"subaccount": sub},
            retry=True,
        )

    async def amend_order(
        self,
        order_id: str,
        ticker: str,
        side: BookSide,
        count: float,
        *,
        price: float | None = None,
        expiration_ts: int | None = None,
    ) -> dict[str, Any]:
        if side not in ("bid", "ask"):
            raise ValueError(f"side must be 'bid' or 'ask', got {side!r}")
        if count <= 0.0:
            raise ValueError(f"count must be positive, got {count}")
        body: dict[str, Any] = {
            "ticker": ticker,
            "side": side,
            "count": f"{count:.2f}",
        }
        if price is not None:
            if not (0.0 < price < 1.0):
                raise ValueError(f"amend price must be strictly between 0 and 1, got {price}")
            body["price"] = f"{price:.4f}"
        if expiration_ts is not None:
            body["expiration_time"] = int(expiration_ts)
        return await self._write_request(
            "POST",
            f"/portfolio/events/orders/{order_id}/amend",
            token_cost=self.tokens_per_write,
            json_body=body,
            retry=False,
        )

    async def extend_lease(
        self,
        order_id: str,
        ticker: str,
        side: BookSide,
        count: float,
        expiration_ts: int,
    ) -> dict[str, Any]:
        return await self.amend_order(
            order_id=order_id,
            ticker=ticker,
            side=side,
            count=count,
            price=None,
            expiration_ts=expiration_ts,
        )


__all__ = [
    "ADVANCED_WRITE_CAPACITY",
    "ADVANCED_WRITE_REFILL_PER_SEC",
    "AsyncKalshiExecutor",
    "BatchCancelItem",
    "DEMO",
    "HourlyOrderLimiter",
    "OrderRateLimitError",
    "OrderRequest",
    "PROD",
    "WriteTokenBucket",
]
