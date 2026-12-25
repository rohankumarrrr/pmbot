"""KalshiBroker against an in-process fake exchange: signing, idempotency, crash recovery, kill switch."""

import base64
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot.execution.brokers import KalshiBroker, client_order_id
from pmbot.kalshi.client import DEMO, DEMO_READ, PROD, PROD_READ, KalshiClient, KalshiError, resolve_read_base_url
from pmbot.ledger.db import Ledger

P = "/trade-api/v2"


class FakeExchange:
    """Just enough of Kalshi's order API to exercise the broker, with real signature checks."""

    def __init__(self, public_key):
        self.public_key = public_key
        self.orders: dict[str, dict] = {}      # order_id -> order
        self.fills: list[dict] = []
        self.group_triggered = False
        self.fail_next_create: str | None = None   # 'drop' = accept the order but lose the response
        self.requests: list[tuple[str, str]] = []
        self.positions: dict[str, float] = {}    # ticker -> net contracts, positive is YES

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.requests.append((req.method, path))
        ts, sig = req.headers.get("KALSHI-ACCESS-TIMESTAMP"), req.headers.get("KALSHI-ACCESS-SIGNATURE")
        try:
            self.public_key.verify(base64.b64decode(sig), f"{ts}{req.method}{path}".encode())
        except Exception:
            return httpx.Response(401, json={"error": {"code": "invalid_signature"}})
        if abs(time.time() * 1000 - int(ts)) > 30_000:
            return httpx.Response(401, json={"error": {"code": "header_timestamp_expired"}})
        if req.method in ("POST", "PUT") and "application/json" not in req.headers.get("content-type", ""):
            return httpx.Response(400, json={"code": "invalid_content_type", "message": "invalid_content_type"})

        if req.method == "POST" and path == f"{P}/portfolio/order_groups/create":
            return httpx.Response(201, json={"order_group_id": "grp-1"})
        if req.method == "PUT" and path == f"{P}/portfolio/order_groups/grp-1/trigger":
            self.group_triggered = True
            self._cancel_everything()
            return httpx.Response(200, json={})
        if req.method == "POST" and path == f"{P}/portfolio/events/orders":
            body = json.loads(req.content)
            if any(o["client_order_id"] == body["client_order_id"] and o["status"] == "resting" for o in self.orders.values()):
                return httpx.Response(409, json={"error": {"code": "order_already_exists"}})
            if self.group_triggered:
                return httpx.Response(400, json={"error": {"code": "exceeded_order_group_contracts_limit"}})
            assert body["post_only"] is True and body["order_group_id"] == "grp-1"
            oid = f"ord-{len(self.orders) + 1}"
            self.orders[oid] = {"order_id": oid, "client_order_id": body["client_order_id"], "ticker": body["ticker"],
                                "book_side": body["side"], "yes_price_dollars": body["price"], "status": "resting",
                                "fill_count_fp": "0.00", "initial_count_fp": body["count"],
                                "expiration_time": body.get("expiration_time"), "reduce_only": body["reduce_only"]}
            if self.fail_next_create == "drop":
                self.fail_next_create = None
                raise httpx.ReadTimeout("response lost", request=req)
            return httpx.Response(201, json={"order_id": oid, "client_order_id": body["client_order_id"],
                                             "fill_count": "0.00", "remaining_count": body["count"], "ts_ms": 1})
        if req.method == "POST" and path.startswith(f"{P}/portfolio/events/orders/") and path.endswith("/amend"):
            order, body = self.orders.get(path.split("/")[-2]), json.loads(req.content)
            if not order or order["status"] != "resting":
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            assert (body["price"], body["count"], body["side"]) == (order["yes_price_dollars"], order["initial_count_fp"], order["book_side"])
            order["expiration_time"] = body["expiration_time"]
            return httpx.Response(200, json={"order_id": order["order_id"], "ts_ms": 1})
        if req.method == "DELETE" and path == f"{P}/portfolio/events/orders":
            self._cancel_everything()
            return httpx.Response(204)
        if req.method == "DELETE" and path.startswith(f"{P}/portfolio/events/orders/"):
            oid = path.rsplit("/", 1)[1]
            if oid not in self.orders:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            self.orders[oid]["status"] = "canceled"
            return httpx.Response(200, json={})
        if req.method == "GET" and path == f"{P}/portfolio/orders":
            want = req.url.params.get("status")
            return httpx.Response(200, json={"orders": [o for o in self.orders.values() if not want or o["status"] == want],
                                             "cursor": ""})
        if req.method == "GET" and path == f"{P}/portfolio/positions":
            return httpx.Response(200, json={"market_positions": [{"ticker": t, "position_fp": f"{n:.2f}"}
                                                                  for t, n in self.positions.items()], "cursor": ""})
        if req.method == "GET" and path == f"{P}/portfolio/fills":
            return httpx.Response(200, json={"fills": self.fills, "cursor": ""})
        return httpx.Response(404, json={"error": {"code": "no_route", "path": path}})

    def _cancel_everything(self):
        for o in self.orders.values():
            if o["status"] == "resting":
                o["status"] = "canceled"

    def execute(self, order_id: str, count: float, fee: str = "0.0000"):
        o = self.orders[order_id]
        o["status"], o["fill_count_fp"] = "executed", f"{count:.2f}"
        self.fills.append({"fill_id": f"fill-{len(self.fills) + 1}", "order_id": order_id, "ticker": o["ticker"],
                           "count_fp": f"{count:.2f}", "fee_cost": fee, "created_time": "2026-11-16T12:00:00Z"})


@pytest.fixture
def rig():
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    exchange = FakeExchange(key.public_key())
    client = KalshiClient("https://fake.exchange", "key-1", pem, max_rps=1000)
    client._http = httpx.Client(base_url="https://fake.exchange", transport=httpx.MockTransport(exchange.handler))
    ledger = Ledger(":memory:")
    ledger.insert("markets", {"ticker": "T-1", "event_ticker": "T", "series_ticker": "S", "status": "active"})
    return exchange, KalshiBroker(ledger, client, "demo"), ledger


def status(ledger, decision):
    return ledger.one("SELECT status FROM orders WHERE client_order_id=?", [client_order_id(decision)])["status"]


def test_signed_order_rests_and_buying_no_becomes_a_yes_ask(rig):
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "no", 0.60, 10, 3600)
    (order,) = exchange.orders.values()
    assert (order["book_side"], order["yes_price_dollars"], order["initial_count_fp"]) == ("ask", "0.4000", "10.00")
    assert status(ledger, "d1") == "resting"


def test_an_offer_is_sent_only_if_the_exchange_shows_the_position_it_closes(rig):
    """A resting order cannot be reduce-only on Kalshi, so the position is read from the exchange first."""
    exchange, broker, ledger = rig
    assert broker.place("d1", "T-1", "no", 0.58, 10, 3600, closing=True) is None      # nothing held: it would open a position
    exchange.positions["T-1"] = -10.0                                                 # 10 NO held: a NO bid would add to it
    assert broker.place("d2", "T-1", "no", 0.58, 10, 3600, closing=True) is None
    exchange.positions["T-1"] = 6.0                                                   # 6 YES held: too few for 10
    assert broker.place("d3", "T-1", "no", 0.58, 10, 3600, closing=True) is None
    assert not exchange.orders and ledger.one("SELECT COUNT(*) AS n FROM orders")["n"] == 0
    assert ledger.one("SELECT COUNT(*) AS n FROM risk_events WHERE kind='offer_refused'")["n"] == 3
    exchange.positions["T-1"] = 10.0
    assert broker.place("d4", "T-1", "no", 0.58, 10, 3600, closing=True)
    (order,) = exchange.orders.values()
    assert (order["book_side"], order["yes_price_dollars"], order["reduce_only"]) == ("ask", "0.4200", False)


def test_orders_cancelled_on_the_exchange_are_noticed(rig):
    """Twice in one day the demo exchange cancelled every resting order and nothing in the ledger said so."""
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    broker.place("d2", "T-1", "no", 0.55, 10, 3600)
    broker.cancel(client_order_id("d2"), "test")                    # the bot's own cancel is not an exchange cancel
    broker.sync()
    assert ledger.one("SELECT COUNT(*) AS n FROM risk_events WHERE kind='cancelled_by_exchange'")["n"] == 0
    exchange._cancel_everything()                                   # a trading pause, say
    broker.sync()
    (event,) = ledger.query("SELECT detail FROM risk_events WHERE kind='cancelled_by_exchange'")
    assert event["detail"].startswith("1 of 1 resting orders were cancelled on the exchange")
    assert status(ledger, "d1") == "cancelled"


def test_bad_signature_is_rejected(rig):
    exchange, broker, ledger = rig
    exchange.public_key = Ed25519PrivateKey.generate().public_key()
    assert broker.place("d1", "T-1", "yes", 0.40, 10, 3600) is None
    assert not exchange.orders


def test_replaying_a_decision_sends_one_order(rig):
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    assert len(exchange.orders) == 1


def test_order_writes_are_never_retried(rig):
    exchange, broker, ledger = rig
    exchange.fail_next_create = "drop"
    with pytest.raises(httpx.ReadTimeout):
        broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    creates = [r for r in exchange.requests if r == ("POST", f"{P}/portfolio/events/orders")]
    assert len(creates) == 1


def test_crash_after_submit_is_recovered_by_reconciliation(rig):
    """The exchange accepted the order but we never saw the reply: the ledger row must not stay orphaned."""
    exchange, broker, ledger = rig
    exchange.fail_next_create = "drop"
    with pytest.raises(httpx.ReadTimeout):
        broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    assert status(ledger, "d1") == "submitting"
    broker.sync()
    assert status(ledger, "d1") == "resting"
    assert ledger.one("SELECT exchange_order_id FROM orders")["exchange_order_id"] == "ord-1"
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)      # restart replays the decision
    assert len(exchange.orders) == 1


def test_fills_are_ingested_once(rig):
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    exchange.execute("ord-1", 10)
    assert broker.sync() == 1
    assert broker.sync() == 0
    row = ledger.one("SELECT side, price, contracts, simulated FROM fills")
    assert (row["side"], row["price"], row["contracts"], row["simulated"]) == ("yes", 0.40, 10, 0)
    assert status(ledger, "d1") == "filled"


def test_kill_switch_cancels_on_exchange_and_blocks_new_orders(rig):
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    broker.place("d2", "T-1", "yes", 0.39, 10, 3600)
    ledger.set_state("halted:demo", "test")
    broker.cancel_all("test")
    ledger.set_state("halted:demo", None)
    assert all(o["status"] == "canceled" for o in exchange.orders.values())
    assert exchange.group_triggered
    assert status(ledger, "d1") == status(ledger, "d2") == "cancelled"
    assert broker.place("d3", "T-1", "yes", 0.40, 10, 3600) is None
    assert status(ledger, "d3") == "rejected"


def test_cancelling_an_order_the_exchange_forgot_is_not_an_error(rig):
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    exchange.orders.clear()
    broker.cancel(client_order_id("d1"), "test")
    assert status(ledger, "d1") == "cancelled"


def test_fill_racing_with_cancel_is_still_synced_and_passes_self_check(rig):
    """If an order fills seconds before cancel() (404 race), sync() must still book the fill and upgrade status."""
    from pmbot.consistency import check
    exchange, broker, ledger = rig
    coid = broker.place("d1", "T-1", "no", 0.95, 10, 3600)
    exchange.execute("ord-1", 10)
    # cancel() sees 404 or already-executed order and marks the row cancelled locally
    exchange.orders.pop("ord-1", None)
    broker.cancel(coid, "would_cross")
    assert status(ledger, "d1") == "cancelled"
    age(ledger)
    # Next sync() must recover the fill even though no resting orders remain
    assert broker.sync() == 1
    assert status(ledger, "d1") == "filled"
    assert check(ledger, broker.client, "demo").ok


# --- self-check ---------------------------------------------------------------

def age(ledger, seconds=600):
    """Make every order old enough that listing lag no longer excuses a mismatch."""
    ledger.execute("UPDATE orders SET created_ts = created_ts - ?", [seconds])


def test_self_check_passes_when_ledger_and_exchange_agree(rig):
    from pmbot.consistency import check
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    broker.place("d2", "T-1", "no", 0.55, 10, 3600)
    exchange.execute("ord-2", 10)
    broker.sync()
    age(ledger)
    r = check(ledger, broker.client, "demo")
    assert r.ok and r.exchange_resting == 1 and r.ledger_resting == 1


def test_self_check_finds_orphans_stale_orders_and_missing_fills(rig):
    from pmbot.consistency import check
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    broker.place("d2", "T-1", "yes", 0.39, 10, 3600)
    broker.place("d3", "T-1", "yes", 0.38, 10, 3600)
    age(ledger)
    ledger.execute("UPDATE orders SET status='cancelled' WHERE client_order_id=?", [client_order_id("d1")])   # ledger forgot it
    exchange.orders["ord-2"]["status"] = "canceled"                                                            # exchange dropped it
    exchange.execute("ord-3", 10)                                                                              # filled, never synced
    r = check(ledger, broker.client, "demo")
    assert r.orphans == [client_order_id("d1")]
    assert r.stale == sorted([client_order_id("d2"), client_order_id("d3")])
    assert len(r.missing_fills) == 1 and not r.ok


def test_self_check_ignores_orders_too_new_for_the_listing_and_other_peoples_orders(rig):
    from pmbot.consistency import check
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    exchange.orders["ord-1"]["status"] = "canceled"          # looks missing, but the order is seconds old
    exchange.orders["manual"] = {"order_id": "manual", "client_order_id": "placed-by-hand", "status": "resting"}
    assert check(ledger, broker.client, "demo").ok


def test_one_bad_check_warns_and_a_second_in_a_row_halts(rig):
    from pmbot.consistency import check_and_react
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)
    age(ledger)
    exchange.orders["ord-1"]["status"] = "canceled"
    assert check_and_react(ledger, broker.client, "demo")[1] is False
    assert ledger.one("SELECT COUNT(*) AS n FROM risk_events WHERE kind='consistency_warning'")["n"] == 1
    assert check_and_react(ledger, broker.client, "demo")[1] is True
    exchange.orders["ord-1"]["status"] = "resting"           # back in agreement: the streak resets
    assert check_and_react(ledger, broker.client, "demo")[1] is False
    assert ledger.get_state("inconsistent_streak:demo") == 0


# --- order leases ------------------------------------------------------------

def test_orders_carry_a_short_lease_that_renew_pushes_forward(rig):
    exchange, broker, ledger = rig
    broker.lease_s = 900
    broker.place("d1", "T-1", "no", 0.60, 10, 7 * 86400)
    (order,) = exchange.orders.values()
    assert abs(order["expiration_time"] - (time.time() + 900)) < 5      # 15 minutes on the exchange, not 7 days
    assert broker.renew() == 0                                          # nothing to push yet

    ledger.execute("UPDATE orders SET expires_ts = expires_ts - 600")   # ten minutes later
    order["expiration_time"] -= 600
    assert broker.renew() == 1
    assert abs(order["expiration_time"] - (time.time() + 900)) < 5
    assert status(ledger, "d1") == "resting"


def test_a_renewal_the_exchange_refuses_leaves_the_order_to_lapse(rig):
    exchange, broker, ledger = rig
    broker.lease_s = 900
    broker.place("d1", "T-1", "yes", 0.40, 10, 7 * 86400)
    ledger.execute("UPDATE orders SET expires_ts = expires_ts - 600")
    before = ledger.one("SELECT expires_ts FROM orders")["expires_ts"]
    next(iter(exchange.orders.values()))["status"] = "canceled"        # gone on the exchange; the ledger has not synced yet
    assert broker.renew() == 0                                          # no exception: lapsing is the safe direction
    assert ledger.one("SELECT expires_ts FROM orders")["expires_ts"] == before
    assert ledger.one("SELECT kind FROM risk_events ORDER BY id DESC LIMIT 1")["kind"] == "lease_renew_failed"


def test_order_in_progress_leaves_order_submitting_for_sync(rig):
    exchange, broker, ledger = rig
    base_handler = exchange.handler

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"{P}/portfolio/events/orders":
            resp = base_handler(req)
            assert resp.status_code == 201
            return httpx.Response(409, json={"error": {"code": "order_in_progress"}})
        return base_handler(req)

    broker.client._http = httpx.Client(base_url="https://fake.exchange", transport=httpx.MockTransport(handler))
    coid = broker.place("d-inprog", "T-1", "yes", 0.40, 10, 3600)
    assert coid == client_order_id("d-inprog")
    assert status(ledger, "d-inprog") == "submitting"
    assert ledger.one("SELECT COUNT(*) AS n FROM risk_events WHERE kind='order_rejected'")["n"] == 0
    broker.sync()
    assert status(ledger, "d-inprog") == "resting"


def test_cancel_all_is_never_retried(rig):
    exchange, broker, ledger = rig
    attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if req.method == "DELETE" and req.url.path == f"{P}/portfolio/events/orders":
            attempts += 1
            return httpx.Response(429, json={"error": {"code": "too_many_requests"}})
        return exchange.handler(req)

    broker.client._http = httpx.Client(base_url="https://fake.exchange", transport=httpx.MockTransport(handler))
    with pytest.raises(KalshiError) as exc_info:
        broker.client.cancel_all(subaccount=0)
    assert exc_info.value.status == 429
    assert attempts == 1


@pytest.mark.parametrize("refusal", [429, 503, "dropped"])
def test_a_refused_cancel_all_still_triggers_the_order_group(rig, refusal):
    exchange, broker, ledger = rig
    broker.place("d1", "T-1", "yes", 0.40, 10, 3600)

    def handler(req: httpx.Request) -> httpx.Response:
        if (req.method, req.url.path) == ("DELETE", f"{P}/portfolio/events/orders"):
            if refusal == "dropped":
                raise httpx.ConnectError("connection refused", request=req)
            return httpx.Response(refusal, json={"error": {"code": "refused"}})
        return exchange.handler(req)

    broker.client._http = httpx.Client(base_url="https://fake.exchange", transport=httpx.MockTransport(handler))
    ledger.set_state("halted:demo", "daily loss")
    with pytest.raises((KalshiError, httpx.ConnectError), match="refused"):
        broker.cancel_all("daily loss")
    assert exchange.group_triggered
    assert [o["status"] for o in exchange.orders.values()] == ["canceled"]
    assert ledger.get_state("last_cancel_all:demo") is None
    broker.sync()
    assert status(ledger, "d1") == "cancelled"


def test_kalshi_client_routes_gets_to_dedicated_read_hosts_and_writes_to_trading_hosts():
    assert resolve_read_base_url(PROD) == PROD_READ
    assert resolve_read_base_url("https://api.elections.kalshi.com/") == PROD_READ
    assert resolve_read_base_url(DEMO) == DEMO_READ
    assert resolve_read_base_url("https://demo-api.kalshi.co") == DEMO_READ
    assert resolve_read_base_url("https://fake.exchange/") == "https://fake.exchange"
    assert resolve_read_base_url(PROD, "https://custom-read.local/") == "https://custom-read.local"

    key = Ed25519PrivateKey.generate()
    pub = key.public_key()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())

    for base_url, expected_read_url in ((PROD, PROD_READ), (DEMO, DEMO_READ)):
        seen: list[tuple[str, str, str]] = []
        get_attempts = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal get_attempts
            seen.append((req.method, f"{req.url.scheme}://{req.url.host}", req.url.path))
            if "KALSHI-ACCESS-SIGNATURE" in req.headers:
                ts = req.headers["KALSHI-ACCESS-TIMESTAMP"]
                sig = req.headers["KALSHI-ACCESS-SIGNATURE"]
                pub.verify(base64.b64decode(sig), f"{ts}{req.method}{req.url.path}".encode())
            if req.method == "GET" and req.url.path == f"{P}/portfolio/balance":
                get_attempts += 1
                if get_attempts == 1:
                    return httpx.Response(429, json={"error": {"code": "too_many_requests"}})
                return httpx.Response(200, json={"balance": 10000})
            if req.method == "GET" and req.url.path == f"{P}/exchange/status":
                return httpx.Response(200, json={"exchange_active": True})
            if req.method == "POST" and req.url.path == f"{P}/portfolio/order_groups/create":
                return httpx.Response(201, json={"order_group_id": "grp-1"})
            if req.method == "DELETE" and req.url.path == f"{P}/portfolio/events/orders/ord-1":
                return httpx.Response(200, json={})
            return httpx.Response(404)

        client = KalshiClient(
            base_url,
            "key-1",
            pem,
            max_rps=1000,
            max_retries=2,
            transport=httpx.MockTransport(handler),
        )
        assert client.base_url == base_url
        assert client.read_base_url == expected_read_url
        assert client._read_http is not None
        assert client.exchange_status() == {"exchange_active": True}
        assert client.balance() == {"balance": 10000}
        assert client.create_order_group(10) == {"order_group_id": "grp-1"}
        assert client.cancel_order("ord-1") == {}
        client.close()
        assert client._http.is_closed and client._read_http.is_closed
        assert seen == [
            ("GET", expected_read_url, f"{P}/exchange/status"),
            ("GET", expected_read_url, f"{P}/portfolio/balance"),
            ("GET", expected_read_url, f"{P}/portfolio/balance"),
            ("POST", base_url, f"{P}/portfolio/order_groups/create"),
            ("DELETE", base_url, f"{P}/portfolio/events/orders/ord-1"),
        ]
