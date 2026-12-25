"""Market catalog: pull open events and markets from Kalshi into the ledger."""

from __future__ import annotations

import datetime as dt
import hashlib
import sys
from dataclasses import dataclass, field

import httpx

from .kalshi.client import KalshiClient, KalshiError, count, dollars
from .ledger.db import Ledger, now

SERIES_REFRESH_S = 86400
SERIES_RETRY_S = 3600


def ts(value: str | None) -> int | None:
    if not value:
        return None
    return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


@dataclass(slots=True)     # about 200,000 of these are held at once, so no per-object dict
class Quote:
    ticker: str
    event_ticker: str
    series_ticker: str
    category: str
    fee_type: str
    fee_multiplier: float
    title: str
    yes_sub_title: str
    mutually_exclusive: bool
    n_event_markets: int
    yes_bid: float
    yes_ask: float
    yes_bid_size: float
    yes_ask_size: float
    last_price: float
    volume: float
    volume_24h: float
    open_interest: float
    open_ts: int | None
    close_ts: int | None
    expected_expiration_ts: int | None
    can_close_early: bool
    rules: str               # empty after the catalog pull; attach_rules() fills it for the few markets being forecast
    price_ranges: list[tuple[float, float, float]] = field(default_factory=list)   # (start, end, step)
    previous_price: float = 0.0    # last trade price a day earlier; 0 if none
    exchange_index: int = 0        # Kalshi keeps a separate cash balance per exchange shard; 0 is the default one

    def tick(self, price: float) -> float:
        """Minimum price increment at this price level."""
        for start, end, step in self.price_ranges:
            if start - 1e-9 <= price < end + 1e-9:
                return step
        return 0.01

    @property
    def decides_ts(self) -> int | None:
        """When the outcome is expected to be known: the earlier of the close and the expected expiration.
        Daily markets can stay open a week past the day that decides them; the close alone hid that, and
        the live bot bid on gas-price buckets whose answer was hours away (2026-11-20)."""
        times = [t for t in (self.close_ts, self.expected_expiration_ts) if t]
        return min(times) if times else None

    @property
    def two_sided(self) -> bool:
        return 0.0 < self.yes_bid < self.yes_ask < 1.0

    @property
    def mid(self) -> float:
        return (self.yes_bid + self.yes_ask) / 2

    @property
    def spread(self) -> float:
        return self.yes_ask - self.yes_bid


def day_ago_price(m: dict) -> float:
    """What the market was worth a day earlier: the last trade then, or with no trade the midpoint of that
    day's two-sided book. 0 if neither exists.

    Thin markets often have no trade a day back. Reading that as "no price to compare" left the
    moving-price filter blind exactly where prices jump: the live bot bid 29c on a contract whose book
    had been 50c/95c a day earlier and was 2c/5c within the hour (2026-11-20).
    """
    last = dollars(m.get("previous_price_dollars"))
    if last > 0:
        return last
    bid, ask = dollars(m.get("previous_yes_bid_dollars")), dollars(m.get("previous_yes_ask_dollars"))
    return (bid + ask) / 2 if 0 < bid < ask < 1 else 0.0


def rules_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def sync_series(client: KalshiClient, ledger: Ledger) -> dict[str, dict]:
    rows = client.series_list()
    stamp = now()
    ledger.insert_many("series", [
        {"ticker": s["ticker"], "title": s.get("title"), "category": s.get("category"),
         "frequency": s.get("frequency"), "fee_type": s.get("fee_type"),
         "fee_multiplier": s.get("fee_multiplier"), "tags": s.get("tags") or [], "updated_ts": stamp}
        for s in rows
    ], replace=True)
    return {s["ticker"]: s for s in rows}


def load_series(ledger: Ledger) -> dict[str, dict]:
    return {r["ticker"]: dict(r) for r in ledger.query("SELECT * FROM series")}


def current_series(client: KalshiClient, ledger: Ledger) -> dict[str, dict]:
    known = load_series(ledger)
    downloaded = max((s["updated_ts"] or 0 for s in known.values()), default=0)
    tried = ledger.get_state("series_refresh_tried") or 0
    if known and (now() - downloaded < SERIES_REFRESH_S or now() - tried < SERIES_RETRY_S):
        return known
    ledger.set_state("series_refresh_tried", now())
    try:
        return {**known, **sync_series(client, ledger)}
    except (KalshiError, httpx.HTTPError) as e:
        if not known:
            raise
        ledger.risk_event("series_refresh_failed", repr(e)[:300])
        return known


def pull_open_quotes(client: KalshiClient, ledger: Ledger, series: dict[str, dict] | None = None) -> list[Quote]:
    """Every open market in a non-parlay event, with the event and market rows upserted.

    The catalog is about 200,000 markets, so this is written to stay small in memory: rows go to the
    ledger in batches as pages arrive, rules text (most of the bytes) is stored but not kept on the
    quotes, and values that repeat across markets are shared. That took a cycle's peak memory from
    about 980 MB to about 500 MB, which is what lets the bot run on a 1 GB server.
    """
    series = series or current_series(client, ledger)
    stamp = now()
    quotes: list[Quote] = []
    event_rows, market_rows = [], []
    shared_ranges: dict[tuple, list[tuple[float, float, float]]] = {}
    # Rows already in the ledger are never rewritten (first_seen_ts is kept), so only those not in the last
    # pull are built and sent. Writing all 200,000 every cycle was about 40% of the cycle's CPU time.
    last_events, last_markets = getattr(ledger, "_last_complete_pull", ((), ()))

    def flush() -> None:
        ledger.insert_many("events", event_rows)
        ledger.insert_many("markets", market_rows)  # INSERT OR IGNORE keeps first_seen_ts
        event_rows.clear()
        market_rows.clear()

    for ev in client.events(status="open", with_nested_markets=True):
        markets = [m for m in ev.get("markets") or [] if m.get("status") == "active" and m.get("market_type") == "binary"]
        if not markets:
            continue
        ser = series.get(ev["series_ticker"], {})
        event_ticker, series_ticker = sys.intern(ev["event_ticker"]), sys.intern(ev["series_ticker"])
        category = sys.intern(ser.get("category") or ev.get("category") or "")
        fee_type = sys.intern(ser.get("fee_type") or "quadratic")
        fee_multiplier = float(ser.get("fee_multiplier") or 1.0)
        if event_ticker not in last_events:
            event_rows.append({
                "event_ticker": event_ticker, "series_ticker": series_ticker, "title": ev.get("title"),
                "sub_title": ev.get("sub_title"), "mutually_exclusive": ev.get("mutually_exclusive"),
                "first_seen_ts": stamp,
            })
        for m in markets:
            ranges = tuple((float(r["start"]), float(r["end"]), float(r["step"])) for r in m.get("price_ranges") or [])
            q = Quote(
                ticker=m["ticker"], event_ticker=event_ticker, series_ticker=series_ticker,
                category=category, fee_type=fee_type, fee_multiplier=fee_multiplier,
                title=m.get("title") or ev.get("title") or "", yes_sub_title=m.get("yes_sub_title") or "",
                mutually_exclusive=bool(ev.get("mutually_exclusive")), n_event_markets=len(markets),
                yes_bid=dollars(m.get("yes_bid_dollars")), yes_ask=dollars(m.get("yes_ask_dollars")),
                yes_bid_size=count(m.get("yes_bid_size_fp")), yes_ask_size=count(m.get("yes_ask_size_fp")),
                last_price=dollars(m.get("last_price_dollars")), volume=count(m.get("volume_fp")),
                volume_24h=count(m.get("volume_24h_fp")), open_interest=count(m.get("open_interest_fp")),
                open_ts=ts(m.get("open_time")), close_ts=ts(m.get("close_time")),
                expected_expiration_ts=ts(m.get("expected_expiration_time")),
                can_close_early=bool(m.get("can_close_early")), rules="",
                price_ranges=shared_ranges.setdefault(ranges, list(ranges)),
                previous_price=day_ago_price(m),
                exchange_index=int(m.get("exchange_index") or 0),
            )
            quotes.append(q)
            if q.ticker in last_markets:
                continue
            market_rows.append({
                "ticker": q.ticker, "event_ticker": q.event_ticker, "series_ticker": q.series_ticker,
                "title": q.title, "yes_sub_title": q.yes_sub_title, "rules_primary": m.get("rules_primary"),
                "rules_secondary": m.get("rules_secondary"), "open_ts": q.open_ts, "close_ts": q.close_ts,
                "expected_expiration_ts": q.expected_expiration_ts, "can_close_early": q.can_close_early,
                "status": "active", "result": None, "settlement_ts": None,
                "first_seen_ts": stamp, "updated_ts": stamp,
            })
        if len(market_rows) >= 2000:
            flush()
    flush()
    ledger._last_complete_pull = ({q.event_ticker for q in quotes}, {q.ticker for q in quotes})
    return quotes


def attach_rules(client: KalshiClient, quotes: list[Quote]) -> None:
    """Fill in the exchange's current rules text for a few markets (the ones about to be forecast)."""
    live = {m["ticker"]: m for m in client.get("/markets", tickers=",".join(q.ticker for q in quotes), limit=1000).get("markets") or []}
    for q in quotes:
        m = live.get(q.ticker) or {}
        q.rules = "\n\n".join(x for x in (m.get("rules_primary"), m.get("rules_secondary")) if x)


def snapshot(ledger: Ledger, quotes: list[Quote], stamp: int | None = None) -> None:
    stamp = stamp or now()
    ledger.insert_many("snapshots", [
        {"ticker": q.ticker, "ts": stamp, "yes_bid": q.yes_bid, "yes_ask": q.yes_ask,
         "yes_bid_size": q.yes_bid_size, "yes_ask_size": q.yes_ask_size, "last_price": q.last_price,
         "volume": q.volume, "volume_24h": q.volume_24h, "open_interest": q.open_interest}
        for q in quotes
    ])


def watched(ledger: Ledger, mode: str) -> list[str]:
    """Markets to keep pricing every cycle: those with an order of ours, and those where we hold a
    position that has not settled. The second half matters for an order that filled in part and was
    then cancelled: its status is 'cancelled', but the contracts it bought still need a price."""
    rows = ledger.query(
        "SELECT ticker FROM orders WHERE mode=? AND status IN ('resting','partial','filled','partial_cancelled') "
        "UNION SELECT f.ticker FROM fills f JOIN orders o ON o.client_order_id = f.client_order_id "
        "LEFT JOIN markets m ON m.ticker = f.ticker WHERE o.mode=? AND m.result IS NULL", [mode, mode])
    return [r["ticker"] for r in rows]


def pull_followed(client: KalshiClient, ledger: Ledger, mode: str) -> set[str]:
    awaiting_result = [r["ticker"] for r in ledger.query(
        "SELECT t.ticker FROM (SELECT ticker FROM decisions UNION SELECT ticker FROM orders WHERE mode=?) t "
        "LEFT JOIN markets m ON m.ticker = t.ticker WHERE m.result IS NULL", [mode])]
    ordered_in = {r["ticker"] for r in ledger.query("SELECT DISTINCT ticker FROM orders WHERE mode=?", [mode])}
    still_trading: set[str] = set()
    priced: list[dict] = []
    for i in range(0, len(awaiting_result), 100):
        chunk = awaiting_result[i:i + 100]
        for m in client.get("/markets", tickers=",".join(chunk), limit=1000).get("markets") or []:
            if m.get("status") == "active" and m.get("market_type") == "binary":
                still_trading.add(m["ticker"])
                if m["ticker"] in ordered_in:
                    priced.append(m)
    stamp = now()
    ledger.insert_many("snapshots", [
        {"ticker": m["ticker"], "ts": stamp, "yes_bid": dollars(m.get("yes_bid_dollars")), "yes_ask": dollars(m.get("yes_ask_dollars")),
         "yes_bid_size": count(m.get("yes_bid_size_fp")), "yes_ask_size": count(m.get("yes_ask_size_fp")),
         "last_price": dollars(m.get("last_price_dollars")), "volume": count(m.get("volume_fp")),
         "volume_24h": count(m.get("volume_24h_fp")), "open_interest": count(m.get("open_interest_fp"))}
        for m in priced
    ])
    return still_trading


def unsettled(ledger: Ledger, open_tickers: set[str], stamp: int | None = None,
              empty_means_all_closed: bool = False) -> list[str]:
    """Markets we decided on whose result the ledger lacks and that may have stopped trading: within
    an hour of the listed close, or missing from the open catalogue just pulled. Kalshi settles a
    market as soon as its outcome is known, which can be days before the listed close, so the close
    date alone would leave such positions on the books as open.

    An empty `open_tickers` means no catalogue to compare with, and only the close date is used."""
    cutoff = (stamp or now()) + 3600
    rows = ledger.query(
        "SELECT DISTINCT d.ticker, m.close_ts FROM decisions d JOIN markets m ON m.ticker = d.ticker "
        "WHERE m.result IS NULL")
    comparable = bool(open_tickers) or empty_means_all_closed
    out = [r["ticker"] for r in rows
           if (r["close_ts"] is not None and r["close_ts"] < cutoff) or (comparable and r["ticker"] not in open_tickers)]
    # A position whose result is announced but not yet paid is followed until the exchange finalizes it.
    awaiting = ledger.query(
        "SELECT DISTINCT f.ticker FROM fills f JOIN markets m ON m.ticker = f.ticker "
        "WHERE m.result IS NOT NULL AND m.status IN ('determined','disputed','amended')")
    # A held market settled at a value between yes and no, recorded before that value was stored.
    valueless = ledger.query(
        "SELECT DISTINCT f.ticker FROM fills f JOIN markets m ON m.ticker = f.ticker "
        "WHERE m.result = 'scalar' AND m.settlement_value IS NULL")
    seen = set(out)
    return out + [r["ticker"] for r in list(awaiting) + list(valueless) if not (r["ticker"] in seen or seen.add(r["ticker"]))]


def sync_settlements(client: KalshiClient, ledger: Ledger, tickers: list[str]) -> int:
    """Refresh status and result for markets we hold an interest in. Returns how many got a result or were paid."""
    settled = 0
    for i in range(0, len(tickers), 40):
        chunk = tickers[i:i + 40]
        found = {m["ticker"]: m for m in client.get("/markets", tickers=",".join(chunk), limit=1000).get("markets") or []}
        missing = [t for t in chunk if t not in found]
        if missing:
            hist = client.get("/historical/markets", tickers=",".join(missing), limit=1000).get("markets") or []
            found.update({m["ticker"]: m for m in hist})
        was = {r["ticker"]: (r["status"], r["result"], r["settlement_value"]) for r in ledger.query(
            f"SELECT ticker, status, result, settlement_value FROM markets WHERE ticker IN ({','.join('?' * len(found))})",
            list(found))} if found else {}
        for t, m in found.items():
            result = m.get("result") or None
            # Only a 'scalar' result needs its value: YES was paid that many dollars, NO the rest.
            value = m.get("settlement_value_dollars")
            value = float(value) if result == "scalar" and value not in (None, "") else None
            if was.get(t) == (m.get("status"), result, value):
                continue                    # nothing new: a market waiting to be paid is asked about every cycle
            ledger.execute(
                "UPDATE markets SET status=?, result=?, settlement_value=?, settlement_ts=?, updated_ts=? WHERE ticker=?",
                [m.get("status"), result, value, ts(m.get("settlement_ts")), now(), t],
            )
            settled += result in ("yes", "no") or value is not None
    return settled
