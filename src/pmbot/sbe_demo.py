"""SBE Demo Execution Gate (Milestone 3).

Runs real async order execution on Kalshi's DEMO exchange (fake money) driven by
the binary SBE WebSocket feed (`external-api-ws` + `external-feeds`), validating:
  - Real place/cancel/amend round-trip latency (ms) with single-RTT batch cancels.
  - Server-side 15-second rolling `order_group_id` protection + fail-closed
    `/series/fee_changes` maker-fee guard at startup and every 6h. Weather and
    crypto wait for a check that passed; one that errors is repeated a minute later.
  - Private SBE `fill` / `user_orders` / `order_group_updates` real-time tracking
    audited against periodic REST parity checks (`0`-drift gate).
  - Replay-validated alpha upgrades baked in from Day 1:
      * Engine 1 (LIP v2): Bartlett-O'Hara NO-preference / asymmetric YES hurdle,
        Feil-Nendel logit-space closing offers, and queue-preserving `extend_lease`.
      * Engine 3 (Crypto 5 Hz VRP): BTC-first, zero-lookahead near-expiry pin-risk
        gate (`tau <= 1800s & |z| <= 2.0`), `rv >= 0.80` vol-regime gate, and 1D
        PAVA cross-strike monotonicity check.
      * Engine 2 (RFQ): Barzykin-Gueant leg-count winner's-curse shading.

Safety isolation:
  - Strictly bound to Kalshi DEMO (`DEMO` base URL, `env="demo"`).
  - All orders use the `sbe-` client_order_id prefix so legacy `pmbot-demo`
    (`pm-` prefix) never observes orphans or consistency drift.
  - Never calls account-wide `cancel_all()`; shutdown cancels only our own
    `order_group_id` / tracked `sbe-` orders.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import json
import math
import signal
import sqlite3
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from . import catalog, lp
from .config import Config
from .engines import crypto_pricer, rfq_pricer, weather_anchor
from .kalshi import sbe
from .kalshi.async_exec import (
    AsyncKalshiExecutor,
    BatchCancelItem,
    DEMO,
    FeeGuardViolation,
    OrderRateLimitError,
    OrderRequest,
    contracts_left_when_cancelled,
    refused_cancels,
)
from .kalshi.client import KalshiClient, KalshiError, RETRY_STATUS, count, dollars
from .kalshi.ws import ControlMessage, KalshiSBEStream
from .microstructure import cross_strike_consistency, logit_reservation_price
from .orderbook import BookManager
from .sbe_shield import CancelAction, RequoteAction, ShieldConfig, ToxicFlowShield, TrackedQuote

DEFAULT_DEMO_DB = "data/sbe_demo.sqlite"
DEFAULT_DEMO_KEY_DIR = "~/.config/pmbot/demo"
SBE_CLIENT_PREFIX = "sbe-"
EPS = 1e-9
MAX_STOP_CANCEL_S = 30.0
MAX_STOP_READ_WAIT_S = 5.0
MAY_STILL_BOOK_S = 15.0
FEE_GUARD_RETRY_S = 60.0
CRYPTO_SERIES = ("KXBTCD",)
MAX_CONTRACT_COST_USD = 1.0
FINAL_ORDER_STATUSES = ("canceled", "cancelled", "executed", "expired")
LOOKUPS_BEFORE_AN_ORDER_IS_GIVEN_UP = 2
MAX_LOOKUP_WAIT_S = 10.0

DEMO_SCHEMA = """
CREATE TABLE IF NOT EXISTS sbe_demo_orders (
    client_order_id TEXT PRIMARY KEY,
    exchange_order_id TEXT,
    engine TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    contracts REAL NOT NULL,
    closing INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    cancel_reason TEXT,
    place_rtt_ms REAL,
    cancel_rtt_ms REAL,
    placed_ts REAL NOT NULL,
    expires_ts REAL,
    closed_ts REAL
);

CREATE TABLE IF NOT EXISTS sbe_demo_fills (
    fill_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL,
    exchange_order_id TEXT,
    engine TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    contracts REAL NOT NULL,
    fee_cost REAL NOT NULL DEFAULT 0.0,
    fill_ts REAL NOT NULL,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sbe_demo_rfq_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    rfq_id TEXT NOT NULL,
    quote_id TEXT,
    market_ticker TEXT NOT NULL,
    leg_count INTEGER NOT NULL,
    yes_bid REAL NOT NULL,
    no_bid REAL NOT NULL,
    wc_haircut REAL NOT NULL,
    rtt_ms REAL,
    status TEXT NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS sbe_demo_reconcile (
    ts REAL PRIMARY KEY,
    local_resting INTEGER NOT NULL,
    exchange_resting INTEGER NOT NULL,
    orphans INTEGER NOT NULL,
    stale INTEGER NOT NULL,
    drift INTEGER NOT NULL,
    balance_usd REAL NOT NULL,
    shard2_balance_usd REAL NOT NULL,
    order_group_id TEXT
);

CREATE TABLE IF NOT EXISTS sbe_demo_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sbe_lp_accruals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ticker TEXT NOT NULL,
    accrued_usd REAL NOT NULL,
    delta_usd REAL NOT NULL,
    active_quotes INTEGER NOT NULL
);
"""


@dataclass(slots=True)
class DemoGateConfig:
    db_path: str = DEFAULT_DEMO_DB
    key_dir: str = DEFAULT_DEMO_KEY_DIR
    bankroll_usd: float = 60.0
    min_free_cash_usd: float = 25.0
    max_quote_usd: float = 4.0
    max_lp_quotes: int = 8
    max_closing_offers: int = 24
    contracts_per_side: int = 10
    min_contracts: int = 2
    min_bid_price: float = 0.15
    max_bid_price: float = 0.88
    prefer_no_side: bool = True
    lp_no_only: bool = False
    yes_yield_multiplier: float = 2.0
    logit_gamma: float = 0.006
    unwind_cooldown_s: float = 60.0
    max_close_spread: float = 0.12
    close_max_improve_ticks: int = 1
    order_lease_s: int = 900
    lease_renew_before_s: int = 360
    order_group_contracts_limit: int = 150
    max_orders_per_hour: int = 240
    ws_idle_timeout_s: float = 90.0
    skip_held_markets: bool = True
    # Engine 1 pre-entry quietness filter (competing-risks fill-timing replay)
    max_volume_24h: float = 2000.0
    max_day_move: float = 0.08
    min_entry_quiet_s: float = 300.0
    # Engine 1 production LIP program filters (used when allow_prod=True)
    lp_min_expected_payout: float = 1.5
    lp_min_yield_day: float = 0.005
    lp_min_hours_to_close: float = 48.0
    lp_min_hours_left_in_program: float = 6.0
    lp_max_markets_per_family: int = 2
    lp_exclude_categories: tuple[str, ...] = ("Sports", "Crypto", "Mentions")
    lp_exclude_families: tuple[str, ...] = ()
    lp_yes_min_price: float = 0.35
    # Engine 3 replay-validated gates
    crypto_assets: tuple[str, ...] = ("BTC",)
    crypto_min_rvol: float = 0.80
    crypto_pin_max_tau_s: float = 1800.0
    crypto_pin_max_abs_z: float = 2.0
    crypto_max_monotone_viol: float = 0.05
    crypto_max_quotes: int = 4
    # Engine 4 late-day ASOS weather maker execution (736/736 = 100.0% shadow cohort)
    weather_series: tuple[str, ...] = ("KXHIGHNY", "KXHIGHCHI", "KXHIGHMIA", "KXHIGHAUS")
    weather_max_remaining_hours: float = 6.0
    weather_open_max_remaining_hours: float = 2.0
    weather_min_ev: float = 0.01
    weather_min_bid: float = 0.80
    weather_max_bid: float = 0.98
    weather_max_quotes: int = 4
    weather_max_quotes_per_event: int = 1
    weather_cli_rounding_buffer_f: float = 0.5
    weather_max_market_disagreement: float = 0.25
    weather_max_ladder_disagreement: float | None = 0.12
    # Engine 2 RFQ winner's-curse shading
    rfq_wc_per_extra_leg: float = 0.005
    rfq_max_live_quotes_per_hour: int = 20
    rfq: rfq_pricer.RfqPricerConfig = field(default_factory=rfq_pricer.RfqPricerConfig)
    # Loop intervals
    lp_refresh_s: float = 120.0
    crypto_refresh_s: float = 60.0
    weather_refresh_s: float = 300.0
    reconcile_s: float = 60.0
    lease_check_s: float = 60.0
    cancel_retry_base_s: float = 1.0
    cancel_retry_max_s: float = 15.0
    fee_guard_s: float = 21600.0
    heartbeat_s: float = 60.0
    duration_s: float | None = None
    client_prefix: str = SBE_CLIENT_PREFIX
    shares_account: bool = False
    enable_lip: bool = True
    enable_crypto: bool = True
    enable_weather: bool = True
    enable_rfq: bool = True
    watched_zero_fee_series: tuple[str, ...] = (
        "KXBTCD",
        "KXBTC",
        "KXETHD",
        "KXETH",
        "KXSOLD",
        "KXSOL",
        "KXHIGHNY",
        "KXHIGHCHI",
        "KXHIGHMIA",
        "KXHIGHAUS",
    )
    shield: ShieldConfig = field(default_factory=ShieldConfig)


class DemoGateStore:
    def __init__(self, db_path: str | Path = DEFAULT_DEMO_DB) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.path, timeout=30.0)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.executescript(DEMO_SCHEMA)
        self.con.commit()

    def close(self) -> None:
        self.con.commit()
        self.con.close()

    def commit(self) -> None:
        self.con.commit()

    def log_event(self, kind: str, detail: dict[str, Any] | str, ts: float | None = None) -> None:
        now_ts = time.time() if ts is None else ts
        payload = detail if isinstance(detail, str) else json.dumps(detail, separators=(",", ":"))
        self.con.execute(
            "INSERT INTO sbe_demo_events (ts, kind, detail) VALUES (?, ?, ?)",
            [now_ts, kind, payload[:2000]],
        )

    def upsert_order(
        self,
        *,
        client_order_id: str,
        exchange_order_id: str | None,
        engine: str,
        ticker: str,
        side: str,
        price: float,
        contracts: float,
        closing: bool,
        status: str,
        placed_ts: float,
        expires_ts: float | None = None,
        place_rtt_ms: float | None = None,
    ) -> None:
        self.con.execute(
            """INSERT OR REPLACE INTO sbe_demo_orders
               (client_order_id, exchange_order_id, engine, ticker, side, price, contracts,
                closing, status, place_rtt_ms, placed_ts, expires_ts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                client_order_id,
                exchange_order_id,
                engine,
                ticker,
                side,
                price,
                contracts,
                int(closing),
                status,
                place_rtt_ms,
                placed_ts,
                expires_ts,
            ],
        )

    def mark_order_closed(
        self,
        client_order_id: str,
        *,
        status: str,
        cancel_reason: str | None = None,
        cancel_rtt_ms: float | None = None,
        closed_ts: float | None = None,
    ) -> None:
        now_ts = time.time() if closed_ts is None else closed_ts
        self.con.execute(
            """UPDATE sbe_demo_orders
               SET status = ?, cancel_reason = COALESCE(?, cancel_reason),
                   cancel_rtt_ms = COALESCE(?, cancel_rtt_ms), closed_ts = ?
               WHERE client_order_id = ?""",
            [status, cancel_reason, cancel_rtt_ms, now_ts, client_order_id],
        )

    def is_fully_filled(self, client_order_id: str) -> bool:
        row = self.con.execute(
            "SELECT o.contracts, (SELECT SUM(f.contracts) FROM sbe_demo_fills f WHERE f.client_order_id = o.client_order_id) "
            "FROM sbe_demo_orders o WHERE o.client_order_id = ?",
            [client_order_id],
        ).fetchone()
        return row is not None and (row[1] or 0.0) >= row[0] - EPS

    def update_order_expiry(self, client_order_id: str, expires_ts: float) -> None:
        self.con.execute(
            "UPDATE sbe_demo_orders SET expires_ts = ? WHERE client_order_id = ?",
            [expires_ts, client_order_id],
        )

    def insert_fill(
        self,
        *,
        fill_id: str,
        client_order_id: str,
        exchange_order_id: str | None,
        engine: str,
        ticker: str,
        side: str,
        price: float,
        contracts: float,
        fee_cost: float,
        fill_ts: float,
        source: str,
    ) -> None:
        self.con.execute(
            """INSERT OR IGNORE INTO sbe_demo_fills
               (fill_id, client_order_id, exchange_order_id, engine, ticker, side,
                price, contracts, fee_cost, fill_ts, source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                fill_id,
                client_order_id,
                exchange_order_id,
                engine,
                ticker,
                side,
                price,
                contracts,
                fee_cost,
                fill_ts,
                source,
            ],
        )

    def insert_rfq_quote(
        self,
        *,
        ts: float,
        rfq_id: str,
        quote_id: str | None,
        market_ticker: str,
        leg_count: int,
        yes_bid: float,
        no_bid: float,
        wc_haircut: float,
        rtt_ms: float | None,
        status: str,
        detail: str = "",
    ) -> None:
        self.con.execute(
            """INSERT INTO sbe_demo_rfq_quotes
               (ts, rfq_id, quote_id, market_ticker, leg_count, yes_bid, no_bid,
                wc_haircut, rtt_ms, status, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ts,
                rfq_id,
                quote_id,
                market_ticker,
                leg_count,
                yes_bid,
                no_bid,
                wc_haircut,
                rtt_ms,
                status,
                detail[:500],
            ],
        )

    def insert_reconcile(
        self,
        *,
        ts: float,
        local_resting: int,
        exchange_resting: int,
        orphans: int,
        stale: int,
        balance_usd: float,
        shard2_balance_usd: float,
        order_group_id: str | None,
    ) -> None:
        self.con.execute(
            """INSERT OR REPLACE INTO sbe_demo_reconcile
               (ts, local_resting, exchange_resting, orphans, stale, drift,
                balance_usd, shard2_balance_usd, order_group_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ts,
                local_resting,
                exchange_resting,
                orphans,
                stale,
                orphans + stale,
                balance_usd,
                shard2_balance_usd,
                order_group_id,
            ],
        )

    def known_exchange_orders(self) -> dict[str, dict[str, Any]]:
        rows = self.con.execute(
            """SELECT exchange_order_id, client_order_id, engine, ticker, side, price, contracts, closing
               FROM sbe_demo_orders
               WHERE exchange_order_id IS NOT NULL AND exchange_order_id != ''"""
        ).fetchall()
        return {str(r["exchange_order_id"]): dict(r) for r in rows}

    def last_fill_ts_by_ticker(self, since_ts: float) -> dict[str, float]:
        rows = self.con.execute(
            "SELECT ticker, MAX(fill_ts) FROM sbe_demo_fills WHERE fill_ts >= ? GROUP BY ticker", [since_ts]
        ).fetchall()
        return {str(ticker): float(ts) for ticker, ts in rows}

    def opening_fills_since(self, since_ts: float) -> list[tuple[float, str, float]]:
        rows = self.con.execute(
            """SELECT f.fill_ts, f.ticker, f.price * f.contracts + f.fee_cost
               FROM sbe_demo_fills f LEFT JOIN sbe_demo_orders o ON o.client_order_id = f.client_order_id
               WHERE f.fill_ts >= ? AND COALESCE(o.closing, 0) = 0""",
            [since_ts],
        ).fetchall()
        return [(float(ts), str(ticker), float(cost)) for ts, ticker, cost in rows]

    def orders_left_resting(self, now_ts: float) -> list[sqlite3.Row]:
        return self.con.execute(
            "SELECT * FROM sbe_demo_orders WHERE status IN ('resting', 'unanswered') AND expires_ts > ?", [now_ts]
        ).fetchall()

    def unanswered_orders(self) -> list[sqlite3.Row]:
        return self.con.execute("SELECT * FROM sbe_demo_orders WHERE status = 'unanswered'").fetchall()

    def update_unanswered_order(self, client_order_id: str, *, exchange_order_id: str, status: str) -> None:
        self.con.execute(
            """UPDATE sbe_demo_orders SET exchange_order_id = ?, status = ?, closed_ts = CASE WHEN ? THEN NULL ELSE ? END
               WHERE client_order_id = ? AND status = 'unanswered'""",
            [exchange_order_id, status, status == "unanswered", time.time(), client_order_id],
        )

    def set_exchange_order_id(self, client_order_id: str, exchange_order_id: str) -> None:
        self.con.execute(
            """UPDATE sbe_demo_orders SET exchange_order_id = ?
               WHERE client_order_id = ? AND COALESCE(exchange_order_id, '') = ''""",
            [exchange_order_id, client_order_id],
        )

    def contracts_filled(self, client_order_id: str) -> float:
        return self.con.execute(
            "SELECT COALESCE(SUM(contracts), 0.0) FROM sbe_demo_fills WHERE client_order_id = ?", [client_order_id]
        ).fetchone()[0]

    def existing_fill_ids(self) -> set[str]:
        return {str(r[0]) for r in self.con.execute("SELECT fill_id FROM sbe_demo_fills").fetchall()}

    def insert_lp_accrual(
        self,
        ts: float,
        ticker: str,
        total_usd: float,
        delta_usd: float,
        active_quotes: int,
    ) -> None:
        self.con.execute(
            "INSERT INTO sbe_lp_accruals (ts, ticker, accrued_usd, delta_usd, active_quotes) VALUES (?, ?, ?, ?, ?)",
            [ts, ticker, total_usd, delta_usd, active_quotes],
        )

    def load_accrued_by_ticker(self) -> dict[str, float]:
        rows = self.con.execute(
            "SELECT ticker, COALESCE(SUM(delta_usd), 0.0) AS total FROM sbe_lp_accruals GROUP BY ticker"
        ).fetchall()
        return {str(r["ticker"]): round(float(r["total"]), 6) for r in rows if float(r["total"]) > 0.0}

    def load_recent_lp_accrual_entries(self, min_ts: float) -> list[tuple[float, str, float]]:
        rows = self.con.execute(
            "SELECT ts, ticker, delta_usd FROM sbe_lp_accruals WHERE ts >= ? AND delta_usd > 0.0 ORDER BY ts ASC",
            [float(min_ts)],
        ).fetchall()
        return [(float(r["ts"]), str(r["ticker"]), float(r["delta_usd"])) for r in rows]

    def load_inventory_from_fills(self) -> tuple[dict[str, float], dict[str, float]]:
        """Return (signed_yes_contracts_by_ticker, open_cost_usd_by_ticker) from persisted fills."""
        signed_qty: dict[str, float] = collections.defaultdict(float)
        cost_yes: dict[str, float] = collections.defaultdict(float)
        cost_no: dict[str, float] = collections.defaultdict(float)
        qty_yes: dict[str, float] = collections.defaultdict(float)
        qty_no: dict[str, float] = collections.defaultdict(float)
        rows = self.con.execute(
            "SELECT ticker, side, price, contracts FROM sbe_demo_fills ORDER BY fill_ts ASC"
        ).fetchall()
        for r in rows:
            t = str(r["ticker"])
            side = str(r["side"]).lower()
            p = float(r["price"])
            c = float(r["contracts"])
            if side == "yes":
                signed_qty[t] += c
                qty_yes[t] += c
                cost_yes[t] += p * c
            else:
                signed_qty[t] -= c
                qty_no[t] += c
                cost_no[t] += p * c
        open_cost: dict[str, float] = {}
        for t, net in signed_qty.items():
            if abs(net) < 0.5:
                continue
            if net > 0 and qty_yes[t] > 0:
                open_cost[t] = abs(net) * (cost_yes[t] / qty_yes[t])
            elif net < 0 and qty_no[t] > 0:
                open_cost[t] = abs(net) * (cost_no[t] / qty_no[t])
        return dict(signed_qty), open_cost


def pick_engine1_side_with_optimism_tax(
    yes_bid: float,
    yes_ask: float,
    *,
    min_bid_price: float = 0.15,
    max_bid_price: float = 0.88,
    prefer_no_side: bool = True,
    yes_yield_multiplier: float = 2.0,
) -> tuple[str, float] | None:
    """Apply Bartlett-O'Hara optimism-tax NO-preference to choose passive side & price.

    Empirically verified on 156.65h SBE shadow data (18 YES fills: -63.4% MTM vs
    18 NO fills: +8.2% MTM before LIP rewards).
    Returns `(outcome_side, side_price)` or `None` if neither side passes price floors.
    """
    if not (0.0 < yes_bid < yes_ask < 1.0):
        return None
    no_bid = round(1.0 - yes_ask, 4)
    mid = 0.5 * (yes_bid + yes_ask)
    yes_ok = min_bid_price - EPS <= yes_bid <= max_bid_price + EPS
    no_ok = min_bid_price - EPS <= no_bid <= max_bid_price + EPS
    if not yes_ok and not no_ok:
        return None
    if prefer_no_side:
        # Strongly prefer passive NO unless NO fails floor or market is a high-probability favorite
        # where YES yield dominates by `yes_yield_multiplier`.
        if no_ok and (not yes_ok or mid < 0.55 or (yes_bid * yes_yield_multiplier) < no_bid):
            return ("no", no_bid)
        if yes_ok and mid >= 0.55:
            return ("yes", round(yes_bid, 4))
        return ("no", no_bid) if no_ok else None
    # Symmetric fallback: pick higher-probability side (favorite bias)
    if no_ok and (not yes_ok or no_bid >= yes_bid):
        return ("no", no_bid)
    return ("yes", round(yes_bid, 4))


def compute_logit_closing_offer(
    mid_yes: float,
    held_side: str,
    contracts: float,
    *,
    gamma: float = 0.006,
    tick: float = 0.01,
) -> tuple[str, float]:
    """Compute Feil-Nendel logit-space passive closing offer for held inventory.

    Holding `contracts` of YES => net_yes = +contracts => sell YES (= buy NO at `1 - r_yes`).
    Holding `contracts` of NO  => net_yes = -contracts => sell NO  (= buy YES at `r_yes`).
    """
    net_yes = float(contracts) if held_side == "yes" else -float(contracts)
    r_yes = logit_reservation_price(mid_yes, net_yes, gamma=gamma)
    if held_side == "yes":
        close_side = "no"
        raw_price = 1.0 - r_yes
    else:
        close_side = "yes"
        raw_price = r_yes
    snapped = round(math.floor(raw_price / tick) * tick, 4)
    clamped = min(0.98, max(0.02, snapped))
    return close_side, clamped


def compute_safe_closing_offer(
    yes_bid: float,
    yes_ask: float,
    held_side: str,
    contracts: float,
    *,
    gamma: float = 0.006,
    tick: float = 0.01,
    max_spread: float = 0.12,
    max_improve_ticks: int = 1,
) -> tuple[str, float] | None:
    """Compute a passive post-only closing offer bounded against post-sweep air pockets.

    Returns None when the book is one-sided or wider than `max_spread`, waiting for
    passive makers to refill instead of dumping into a swept air pocket. Otherwise
    bounds the Feil-Nendel logit price to at most `max_improve_ticks` above the
    current resting best bid on the closing side (and strictly below opposing ask).
    """
    if not (0.0 < yes_bid < yes_ask < 1.0):
        return None
    if (yes_ask - yes_bid) > max_spread + 1e-9:
        return None
    mid_yes = 0.5 * (yes_bid + yes_ask)
    close_side, logit_price = compute_logit_closing_offer(
        mid_yes, held_side, contracts, gamma=gamma, tick=tick
    )
    if close_side == "yes":
        opp_best_bid = yes_bid
        opp_best_ask = yes_ask
    else:
        opp_best_bid = round(1.0 - yes_ask, 4)
        opp_best_ask = round(1.0 - yes_bid, 4)
    max_passive = min(
        round(opp_best_ask - tick, 4),
        round(opp_best_bid + max_improve_ticks * tick, 4),
    )
    close_price = min(logit_price, max_passive)
    close_price = round(math.floor((close_price + 1e-12) / tick) * tick, 4)
    if close_price < 0.02 or close_price > 0.98:
        return None
    return close_side, close_price


def shade_rfq_for_winners_curse(
    decision: rfq_pricer.RfqQuoteDecision,
    leg_count: int,
    *,
    wc_per_extra_leg: float = 0.005,
    tick: float = 0.01,
) -> tuple[float, float, float]:
    """Apply Barzykin-Gueant multi-dealer winner's-curse haircut to an RFQ dual bid."""
    extra_legs = max(0, int(leg_count) - 2)
    haircut = round(extra_legs * wc_per_extra_leg, 4)
    yes_bid = max(0.01, round(math.floor((decision.yes_bid - haircut) / tick) * tick, 4))
    no_bid = max(0.01, round(math.floor((decision.no_bid - haircut) / tick) * tick, 4))
    return yes_bid, no_bid, haircut


def filter_crypto_surface_with_replay_gates(
    surface: crypto_pricer.EventVolSurface,
    *,
    allowed_assets: Sequence[str] = ("BTC",),
    min_rvol: float = 0.80,
    pin_max_tau_s: float = 1800.0,
    pin_max_abs_z: float = 2.0,
    max_monotone_viol: float = 0.05,
    min_edge: float = 0.06,
    min_iv_rv_gap: float = 0.20,
    min_price: float = 0.15,
    max_price: float = 0.90,
) -> list[tuple[crypto_pricer.LipQuoteOpportunity, str, float, float]]:
    """Apply replay-validated Engine 3 gates (asset, vol regime, pin risk, 1D PAVA).

    Returns list of `(opportunity, side, price, delta_cancel_usd)` passing all gates.
    """
    asset = crypto_pricer.INDEX_TO_ASSET.get(surface.index_id, "")
    if asset not in allowed_assets:
        return []
    rvol = surface.realized_vol
    if rvol is None or rvol < min_rvol:
        return []
    if surface.atm_implied_vol is None or (surface.atm_implied_vol - rvol) < min_iv_rv_gap:
        return []

    # 1D PAVA monotonicity check across sorted threshold strikes
    opps_sorted = sorted(surface.opportunities, key=lambda o: o.strike)
    viol_by_ticker: dict[str, float] = {}
    if len(opps_sorted) >= 3:
        mids = [0.5 * (o.market_bid + o.market_ask) for o in opps_sorted]
        cons = cross_strike_consistency(mids, mode="decreasing")
        for opp, res in zip(opps_sorted, cons.residuals):
            viol_by_ticker[opp.ticker] = abs(res)

    approved: list[tuple[crypto_pricer.LipQuoteOpportunity, str, float, float]] = []
    for opp in opps_sorted:
        if abs(opp.edge_vs_mid) < min_edge:
            continue
        if viol_by_ticker.get(opp.ticker, 0.0) >= max_monotone_viol:
            continue
        if crypto_pricer.is_pin_risk(
            surface.spot,
            opp.strike,
            surface.tau_sec,
            rvol,
            max_tau_sec=pin_max_tau_s,
            max_abs_z=pin_max_abs_z,
        ):
            continue
        side = "yes" if opp.edge_vs_mid > 0 else "no"
        price = round(opp.market_bid if side == "yes" else (1.0 - opp.market_ask), 4)
        if price < min_price or price > max_price:
            continue
        max_fair_move = max(0.025, 0.5 * abs(opp.edge_vs_mid))
        dc_usd = crypto_pricer.delta_cancel_threshold_usd(opp.delta, max_fair_move)
        approved.append((opp, side, price, dc_usd))
    return approved


def is_market_quiet_for_entry(
    market: dict[str, Any],
    *,
    max_volume_24h: float = 2000.0,
    max_day_move: float = 0.08,
    last_trade_ts: float | None = None,
    now_ts: float | None = None,
    min_quiet_s: float = 300.0,
) -> bool:
    """Competing-risks pre-entry quietness guard for Engine 1 opening quotes.

    Rejects markets with heavy 24h turnover, large intraday repricing, or a recent
    WebSocket trade within `min_quiet_s` (mitigating toxic fast `<30m` fills).
    """
    vol_raw = market.get("volume_24h_fp") if market.get("volume_24h_fp") is not None else market.get("volume_24h")
    if vol_raw is not None:
        if count(vol_raw) > max_volume_24h:
            return False
    yb = dollars(market.get("yes_bid_dollars"))
    ya = dollars(market.get("yes_ask_dollars"))
    prev_px = catalog.day_ago_price(market)
    if 0.0 < yb < ya < 1.0 and 0.0 < prev_px < 1.0:
        mid = 0.5 * (yb + ya)
        if abs(mid - prev_px) > max_day_move + 1e-9:
            return False
    if last_trade_ts is not None and min_quiet_s > 0.0:
        now = time.time() if now_ts is None else now_ts
        if (now - last_trade_ts) < min_quiet_s:
            return False
    return True


def compute_program_accruals(
    entries: Sequence[tuple[float, str, float]],
    programs: Mapping[str, lp.Program],
) -> dict[str, float]:
    totals: dict[str, float] = {}
    for ts, ticker, delta_usd in entries:
        if delta_usd <= 0.0:
            continue
        prog = programs.get(ticker)
        if prog is None:
            continue
        if prog.start_ts <= ts <= prog.end_ts:
            totals[ticker] = totals.get(ticker, 0.0) + delta_usd
    return {t: round(v, 6) for t, v in totals.items() if v > 0.0}


def select_weather_execution_candidates(
    reports: Sequence[weather_anchor.WeatherEventReport],
    *,
    max_remaining_hours: float = 6.0,
    open_max_remaining_hours: float | None = None,
    min_ev: float = 0.01,
    min_bid: float = 0.80,
    max_bid: float = 0.98,
    max_market_disagreement: float = 0.25,
    max_ladder_disagreement: float | None = None,
    max_ticks_behind_best_bid: int = 0,
) -> list[tuple[weather_anchor.WeatherSignal, str, float, float]]:
    ranked: list[tuple[int, float, weather_anchor.WeatherSignal, str, float]] = []
    for rep in reports:
        if rep.has_sensor_anomaly:
            continue
        if rep.remaining_hours <= 0.0 or rep.remaining_hours > max_remaining_hours:
            continue
        for sig in rep.signals:
            if (
                max_ladder_disagreement is not None
                and sig.hard_bound_state != "dead"
                and rep.ladder_gap > max_ladder_disagreement + 1e-9
            ):
                continue
            if (
                open_max_remaining_hours is not None
                and sig.hard_bound_state == "open"
                and rep.remaining_hours > open_max_remaining_hours
            ):
                continue
            side = sig.favorite_side
            bid = sig.favorite_maker_bid
            if side not in ("yes", "no") or bid is None:
                continue
            if 0.0 < sig.market_bid < sig.market_ask < 1.0:
                mkt_mid = 0.5 * (sig.market_bid + sig.market_ask)
                if abs(sig.fair_prob - mkt_mid) > max_market_disagreement + 1e-9:
                    continue
            price = round(float(bid), 4)
            if price < min_bid or price > max_bid:
                continue
            if sig.favorite_ev_per_contract < min_ev:
                continue
            # Ensure post-only (never cross opposing best ask)
            if side == "yes" and sig.market_ask > 0.0 and price >= sig.market_ask - 1e-9:
                price = round(sig.market_ask - 0.01, 4)
            elif side == "no" and sig.market_bid > 0.0 and price >= (1.0 - sig.market_bid) - 1e-9:
                price = round(1.0 - sig.market_bid - 0.01, 4)
            if price < min_bid or price > max_bid:
                continue
            # Require top-of-book competitiveness (never lock up cash behind a 0.99 dead-book bid)
            if side == "yes":
                fav_best_bid = sig.market_bid
            else:
                fav_best_bid = round(1.0 - sig.market_ask, 4) if 0.0 < sig.market_ask < 1.0 else 0.0
            if fav_best_bid > price + max_ticks_behind_best_bid * 0.01 + 1e-9:
                continue
            priority = 2 if sig.hard_bound_state in ("dead", "locked") else 1
            ranked.append((priority, sig.favorite_ev_per_contract, sig, side, price))
    ranked.sort(key=lambda x: (-x[0], -x[1]))
    return [(sig, side, price, ev) for _, ev, sig, side, price in ranked]


@dataclass(slots=True)
class _LiveOrder:
    client_order_id: str
    exchange_order_id: str
    engine: str
    ticker: str
    side: str
    price: float
    contracts: float
    remaining: float
    closing: bool
    placed_ts: float
    expires_ts: float
    exchange_index: int = 0
    # Optional crypto delta-cancel tracking
    index_id: str | None = None
    spot_at_place: float = 0.0
    delta_cancel_usd: float = math.inf
    adverse_sign: int = 1

    @classmethod
    def from_ledger(cls, row: sqlite3.Row) -> _LiveOrder:
        return cls(
            client_order_id=row["client_order_id"],
            exchange_order_id=row["exchange_order_id"] or "",
            engine=row["engine"],
            ticker=row["ticker"],
            side=row["side"],
            price=row["price"],
            contracts=row["contracts"],
            remaining=row["contracts"],
            closing=bool(row["closing"]),
            placed_ts=row["placed_ts"],
            expires_ts=row["expires_ts"],
            exchange_index=2 if row["engine"] == "cry" else 0,
        )


@dataclass
class _AwaitedFill:
    order: _LiveOrder
    since: float
    contracts: float
    ended_as: str = "filled"
    times_not_found: int = 0

    @property
    def cost(self) -> float:
        return 0.0 if self.order.closing else self.order.price * self.contracts


def load_demo_clients(
    key_dir: str | Path = DEFAULT_DEMO_KEY_DIR,
    *,
    max_orders_per_hour: int = 240,
) -> tuple[KalshiClient, AsyncKalshiExecutor]:
    d = Path(key_dir).expanduser()
    key_id = (d / "key_id").read_text().strip()
    key_pem = (d / "private_key.pem").read_bytes()
    sync_client = KalshiClient(DEMO, key_id=key_id, private_key_pem=key_pem)
    async_exec = AsyncKalshiExecutor(
        DEMO,
        key_id=key_id,
        private_key_pem=key_pem,
        max_orders_per_hour=max_orders_per_hour,
    )
    return sync_client, async_exec


class _DaemonThreadExecutor(ThreadPoolExecutor):
    def submit(self, fn, /, *args, **kwargs):
        fut: Future = Future()

        def work() -> None:
            if not fut.set_running_or_notify_cancel():
                return
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:
                fut.set_exception(exc)
            else:
                fut.set_result(result)

        threading.Thread(target=work, name="sbe-read", daemon=True).start()
        return fut

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        pass


class SBEDemoGateRunner:
    """Async SBE Demo execution engine for Engines 1 + 3 + 2."""

    def __init__(
        self,
        cfg: DemoGateConfig,
        *,
        sync_client: KalshiClient | None = None,
        executor: AsyncKalshiExecutor | None = None,
        store: DemoGateStore | None = None,
        allow_prod: bool = False,
        risk_guard: Any | None = None,
        shard_order_groups: dict[int, str] | None = None,
        open_missing_order_groups: Callable[[dict[int, str], Callable[[], bool]], Awaitable[dict[int, str]]] | None = None,
        needs_group_per_shard: bool = False,
    ) -> None:
        self.cfg = cfg
        self._allow_prod = bool(allow_prod)
        self.risk_guard = risk_guard
        self._shard_order_groups: dict[int, str] = dict(shard_order_groups or {})
        self._open_missing_order_groups = open_missing_order_groups
        self._needs_group_per_shard = needs_group_per_shard
        if sync_client is None or executor is None:
            sc, ex = load_demo_clients(cfg.key_dir, max_orders_per_hour=cfg.max_orders_per_hour)
            self.client = sync_client or sc
            self.executor = executor or ex
        else:
            self.client = sync_client
            self.executor = executor
        if not self._allow_prod and ("demo" not in self.client.base_url or "demo" not in self.executor.base_url):
            raise ValueError("SBEDemoGateRunner refuses to run on non-DEMO endpoints")

        self.store = store or DemoGateStore(cfg.db_path)
        self.books = BookManager()
        self._prod_lp_cfg = self._build_prod_lp_cfg()
        self.shield = ToxicFlowShield(
            cfg.shield,
            self._prod_lp_cfg if self._allow_prod else None,
            in_book=True,
        )
        self.cf_buffers: dict[str, crypto_pricer.TickBuffer] = {
            idx: crypto_pricer.TickBuffer(idx)  # type: ignore[arg-type]
            for idx in ("BRTI", "ETHUSD_RTI", "SOLUSD_RTI")
        }

        self.order_group_id: str | None = None
        self.live_orders: dict[str, _LiveOrder] = {}
        self._recent_orders: dict[str, _LiveOrder] = {}
        self.by_exchange_id: dict[str, str] = {}
        self._known_ex_orders: dict[str, dict[str, Any]] = self.store.known_exchange_orders()
        for ex_id, row in self._known_ex_orders.items():
            self.by_exchange_id[ex_id] = str(row["client_order_id"])
        self._seen_fill_ids: set[str] = self.store.existing_fill_ids()
        loaded_pos, loaded_cost = self.store.load_inventory_from_fills()
        self.net_positions: dict[str, float] = collections.defaultdict(float, loaded_pos)
        wall_minus_monotonic = time.time() - time.monotonic()
        self._last_fill_recorded_at: dict[str, float] = {
            ticker: ts - wall_minus_monotonic
            for ticker, ts in self.store.last_fill_ts_by_ticker(time.time() - MAY_STILL_BOOK_S).items()
        }
        self._holdings_unsure_from = time.monotonic()
        self._positions_read_from = math.inf
        self._exchange_positions: dict[str, float] | None = None
        self._exchange_positions_from = -math.inf
        self.open_inventory_cost: dict[str, float] = dict(loaded_cost)
        self._base_accrued_by_ticker: dict[str, float] = self.store.load_accrued_by_ticker()
        self._last_accrued_by_ticker: dict[str, float] = dict(self._base_accrued_by_ticker)
        self._lp_accrual_entries: list[tuple[float, str, float]] = self.store.load_recent_lp_accrual_entries(
            time.time() - 14.0 * 86400.0
        )
        self._lp_active_programs: dict[str, lp.Program] = {}
        self._subscribed_tickers: set[str] = set()
        self._pending_cancel_cids: set[str] = set()
        self._recently_closed_cids: dict[str, float] = {}
        self._orders_were_read = False
        self._orphans_to_cancel: dict[str, dict[str, Any]] = {}
        self._halt_shutdown_done: bool = False
        self._cancel_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self._cancel_failures: dict[str, int] = {}
        self._fee_guard_ok = False
        self._fee_guard_tried = asyncio.Event()
        self._fee_violations: list[FeeGuardViolation] = []
        self._shard_balances: dict[int, float] = {}
        self._shard_balances_from = -math.inf
        self._fills_maybe_not_in_balances: list[tuple[float, int, float]] = [
            (ts - wall_minus_monotonic, self._shard_of(ticker), cost)
            for ts, ticker, cost in self.store.opening_fills_since(time.time() - MAY_STILL_BOOK_S)
        ]
        self._fills_awaited: dict[str, _AwaitedFill] = {}
        for row in self.store.unanswered_orders():
            order = _LiveOrder.from_ledger(row)
            order.remaining -= self.store.contracts_filled(order.client_order_id)
            self._fills_awaited[order.client_order_id] = _AwaitedFill(
                order, order.placed_ts - wall_minus_monotonic, order.remaining
            )
        self._order_lookup: tuple[float, dict[str, _AwaitedFill], asyncio.Future] | None = None
        self._cancel_lookups: dict[str, list[Any]] = {}
        self._account_positions: dict[str, float] | None = None
        self._positions_off_record: dict[str, float] = {}
        self._position_difference: tuple[int | None, float | None] = (None, None)
        self._exchange_portfolio_value_usd: float | None = None
        self._rfq_timestamps: collections.deque[float] = collections.deque()
        self.rfq_game_exposure: rfq_pricer.GameExposureTracker = rfq_pricer.GameExposureTracker()
        self._last_fill_sync_ts: float = 0.0
        self._last_trade_ts: dict[str, float] = {}
        self._last_opening_fill_ts: dict[str, float] = {}
        self._last_any_fill_ts: float = 0.0
        self._last_place_error_status: int | None = None
        self._unanswered_posts: dict[str, asyncio.Future[None]] = {}
        self._being_sent: dict[str, _LiveOrder] = {}
        self._stopping: bool = False
        self._main_ws: KalshiSBEStream | None = None
        self._feeds_ws: KalshiSBEStream | None = None

        self.started_ts = time.time()
        self.events_total = 0
        self.orders_placed = 0
        self.orders_cancelled = 0
        self.fills_received = 0
        self.fills_rest_synced = 0
        self.leases_renewed = 0
        self.rfq_evaluated = 0
        self.rfq_submitted = 0
        self.rfq_game_capped = 0
        self.weather_signals_evaluated = 0
        self.weather_orders_placed = 0
        self.last_drift = 0
        self._place_rtts: collections.deque[float] = collections.deque(maxlen=256)
        self._cancel_rtts: collections.deque[float] = collections.deque(maxlen=256)

    def _total_open_inventory_cost(self) -> float:
        return round(sum(self.open_inventory_cost.values()), 4)

    def evaluate_rfq_quote(
        self,
        request: rfq_pricer.RfqRequest,
        *,
        now_ts: float | None = None,
    ) -> rfq_pricer.RfqQuoteDecision:
        ts = time.time() if now_ts is None else float(now_ts)
        decision = rfq_pricer.generate_rfq_quote(
            request,
            self.cfg.rfq,
            game_exposure=self.rfq_game_exposure.snapshot(),
        )
        if decision.should_quote:
            self.rfq_game_exposure.record_open(
                request.rfq_id,
                request.market_ticker,
                rfq_pricer.extract_request_game_keys(request.legs),
                decision.max_loss_usd,
                request.created_ts or ts,
                game_leg_tickers=rfq_pricer.extract_request_game_leg_tickers(request.legs),
            )
        elif "game_exposure_cap" in decision.rejection_reasons:
            self.rfq_game_capped += 1
        return decision

    def release_rfq_game(self, game_key: str) -> int:
        return self.rfq_game_exposure.release_game(game_key)

    def release_settled_rfq_markets(self, settled_tickers: set[str]) -> int:
        return self.rfq_game_exposure.release_settled_markets(settled_tickers)

    def _sync_rfq_held_settlements(
        self,
        ex_positions: dict[str, float],
        now_ts: float,
        *,
        grace_s: float = 30.0,
    ) -> int:
        if self.rfq_game_exposure.held_count <= 0:
            return 0
        settled_tickers = {
            entry.market_ticker
            for entry in self.rfq_game_exposure.entries.values()
            if entry.state == "held"
            and entry.market_ticker
            and (now_ts - entry.opened_ts) >= grace_s
            and abs(ex_positions.get(entry.market_ticker, 0.0)) < 0.5
        }
        return self.rfq_game_exposure.release_settled_markets(settled_tickers)

    def _positions_may_miss_a_fill(self, ticker: str, read_from: float) -> bool:
        return self._last_fill_recorded_at.get(ticker, -math.inf) >= read_from - MAY_STILL_BOOK_S

    def _holdings_are_unsure(self) -> None:
        self._holdings_unsure_from = time.monotonic()

    def _may_have_filled(self, order: _LiveOrder, contracts: float) -> None:
        self._holdings_are_unsure()
        self._fills_awaited[order.client_order_id] = _AwaitedFill(order, time.monotonic(), contracts)

    def _awaited_fill_arrived(self, client_order_id: str, contracts: float) -> None:
        awaited = self._fills_awaited.get(client_order_id)
        if awaited is not None:
            awaited.contracts -= contracts
            self._record_awaited(awaited)

    def _record_awaited(self, awaited: _AwaitedFill) -> None:
        order = awaited.order
        settled = awaited.contracts <= EPS
        if settled:
            del self._fills_awaited[order.client_order_id]
        self.store.update_unanswered_order(
            order.client_order_id,
            exchange_order_id=order.exchange_order_id,
            status=awaited.ended_as if settled else "unanswered",
        )

    def _remember_exchange_order(self, order: _LiveOrder, exchange_order_id: str) -> None:
        order.exchange_order_id = exchange_order_id
        self.by_exchange_id[exchange_order_id] = order.client_order_id
        self._known_ex_orders[exchange_order_id] = {
            "exchange_order_id": exchange_order_id,
            "client_order_id": order.client_order_id,
            "engine": order.engine,
            "ticker": order.ticker,
            "side": order.side,
            "price": order.price,
            "contracts": order.contracts,
            "closing": int(order.closing),
        }

    def _exchange_says_of_awaited(
        self, client_order_id: str, exchange_order_id: str, status: str, filled: float | None
    ) -> None:
        awaited = self._fills_awaited.get(client_order_id)
        if awaited is None:
            return
        if exchange_order_id and not awaited.order.exchange_order_id:
            self._remember_exchange_order(awaited.order, exchange_order_id)
        awaited.times_not_found = 0
        if status.lower() in FINAL_ORDER_STATUSES and filled is not None:
            awaited.ended_as = status.lower()
            awaited.contracts = filled - self.store.contracts_filled(client_order_id)
        self._record_awaited(awaited)

    def _query_orders_sync(
        self, orders: Sequence[_LiveOrder], *, stop_on_shutdown: bool
    ) -> tuple[dict[str, dict[str, dict[str, Any]]], list[str]]:
        oldest: dict[str, float] = {}
        for order in orders:
            oldest[order.ticker] = min(order.placed_ts, oldest.get(order.ticker, math.inf))
        read: dict[str, dict[str, dict[str, Any]]] = {}
        errors: list[str] = []
        for ticker, placed_ts in oldest.items():
            if stop_on_shutdown and self._stopping:
                break
            try:
                listed = list(self.client.orders(ticker=ticker, min_ts=int(placed_ts) - 120, limit=1000))
                read[ticker] = {str(o.get("client_order_id") or ""): o for o in listed}
            except Exception as exc:
                errors.append(repr(exc)[:200])
        return read, errors

    def _look_up_orders_sync(self, orders: Sequence[_LiveOrder]) -> tuple[dict[str, dict[str, dict[str, Any]]], list[str]]:
        return self._query_orders_sync(orders, stop_on_shutdown=True)

    async def _resolve_orders_without_exchange_id(
        self,
        orders: Sequence[_LiveOrder],
        *,
        reasons: Mapping[str, str] | None = None,
        default_reason: str = "shutdown",
    ) -> tuple[list[_LiveOrder], list[_LiveOrder], str | None]:
        """Look up orders missing an exchange order_id via GET /portfolio/orders so cancels always pass order_id."""
        if not orders:
            return [], [], None
        by_ticker: dict[str, list[_LiveOrder]] = {}
        for o in orders:
            by_ticker.setdefault(o.ticker, []).append(o)

        loop = asyncio.get_running_loop()
        lookup_fn = (
            self._look_up_orders_sync
            if "_look_up_orders_sync" in self.__dict__
            else functools.partial(self._query_orders_sync, stop_on_shutdown=False)
        )
        entries: dict[str, list[Any]] = {}
        for ticker, ticker_orders in by_ticker.items():
            needed_min_ts = min(o.placed_ts for o in ticker_orders)
            existing = self._cancel_lookups.get(ticker)
            if existing is not None and existing[1] <= needed_min_ts:
                entries[ticker] = existing
            else:
                fut = loop.run_in_executor(None, lookup_fn, list(ticker_orders))
                entry: list[Any] = [time.time(), needed_min_ts, fut, False]
                self._cancel_lookups[ticker] = entry
                entries[ticker] = entry

        fresh_futs = [e[2] for e in entries.values() if not e[3]]
        wait_futs = fresh_futs if fresh_futs else [e[2] for e in entries.values()]
        await asyncio.wait(wait_futs, timeout=MAX_LOOKUP_WAIT_S)

        read: dict[str, dict[str, dict[str, Any]]] = {}
        began_by_ticker: dict[str, float] = {}
        errors: list[str] = []
        new_errors: list[str] = []
        for ticker, entry in entries.items():
            began, _, fut, _ = entry
            if not fut.done():
                entry[3] = True
                errors.append("order_lookup_timeout")
                new_errors.append("timeout")
                continue
            was_owner = self._cancel_lookups.get(ticker) is entry
            if was_owner:
                del self._cancel_lookups[ticker]
            try:
                t_read, t_errors = fut.result()
            except Exception as exc:
                err = repr(exc)[:200]
                errors.append(err)
                if was_owner:
                    new_errors.append(err)
                continue
            if t_errors:
                errors.extend(t_errors)
                if was_owner:
                    new_errors.extend(t_errors)
            if ticker in t_read:
                read[ticker] = t_read[ticker]
                began_by_ticker[ticker] = began
        if new_errors:
            self.store.log_event("order_lookup_error", {"failed": len(new_errors), "first": new_errors[0]})

        self.flush_accruals()
        now_ts = time.time()
        to_cancel: list[_LiveOrder] = []
        unresolved: list[_LiveOrder] = []
        for o in orders:
            coid = o.client_order_id
            live = self.live_orders.get(coid)
            if live is None:
                self._forget_pending_cancel(coid)
                continue
            if live.exchange_order_id:
                to_cancel.append(live)
                continue
            listed = read.get(live.ticker)
            if listed is None:
                unresolved.append(live)
                continue
            reason = (reasons or {}).get(coid, default_reason)
            if found := listed.get(coid):
                ex_id = str(found.get("order_id") or "")
                status = str(found.get("status") or "").lower()
                filled_raw = found.get("fill_count_fp")
                filled = None if filled_raw is None else count(filled_raw)
                if ex_id:
                    if found.get("exchange_index") is not None and not live.exchange_index:
                        live.exchange_index = int(found["exchange_index"])
                    self._remember_exchange_order(live, ex_id)
                    self.store.set_exchange_order_id(coid, ex_id)
                if status in FINAL_ORDER_STATUSES:
                    self._forget_pending_cancel(coid)
                    if self.live_orders.pop(coid, None) is not None:
                        self._recently_closed_cids[coid] = now_ts
                        self.shield.remove_quote(coid, now=now_ts)
                        if coid in self._fills_awaited:
                            self._exchange_says_of_awaited(coid, ex_id, status, filled)
                            final_status = "unanswered" if coid in self._fills_awaited else status
                        else:
                            already_filled = self.store.contracts_filled(coid)
                            if filled is None or filled > already_filled + EPS:
                                missing = live.remaining if filled is None else max(0.0, filled - already_filled)
                                self._may_have_filled(live, missing)
                                if coid in self._fills_awaited:
                                    self._fills_awaited[coid].ended_as = status
                                final_status = "unanswered"
                            else:
                                final_status = status
                        self.store.mark_order_closed(
                            coid,
                            status=final_status,
                            cancel_reason=reason if status in ("canceled", "cancelled") else None,
                            closed_ts=now_ts,
                        )
                elif ex_id:
                    to_cancel.append(live)
                else:
                    unresolved.append(live)
            elif began_by_ticker[live.ticker] - live.placed_ts < MAY_STILL_BOOK_S:
                unresolved.append(live)
            else:
                self._forget_pending_cancel(coid)
                if self.live_orders.pop(coid, None) is not None:
                    self._recently_closed_cids[coid] = now_ts
                    self.shield.remove_quote(coid, now=now_ts)
                    if coid not in self._fills_awaited and live.remaining > EPS:
                        self._may_have_filled(live, live.remaining)
                    self.store.mark_order_closed(
                        coid,
                        status="unanswered",
                        cancel_reason=reason,
                        closed_ts=now_ts,
                    )
        self.store.commit()
        first_err = errors[0] if errors else None
        return to_cancel, unresolved, first_err

    async def _look_up_awaited_orders(self) -> None:
        if self._stopping:
            return
        if self._order_lookup is None and self._fills_awaited:
            asked = dict(self._fills_awaited)
            answer = asyncio.get_running_loop().run_in_executor(
                None, self._look_up_orders_sync, [awaited.order for awaited in asked.values()]
            )
            self._order_lookup = (time.monotonic(), asked, answer)
        if self._order_lookup is None:
            return
        began, asked, answer = self._order_lookup
        done, _ = await asyncio.wait([answer], timeout=MAX_LOOKUP_WAIT_S)
        if not done:
            return
        self._order_lookup = None
        read, errors = answer.result()
        if errors:
            self.store.log_event("order_lookup_error", {"failed": len(errors), "first": errors[0]})
        for coid, awaited in asked.items():
            listed = read.get(awaited.order.ticker)
            if listed is None or self._fills_awaited.get(coid) is not awaited:
                continue
            if found := listed.get(coid):
                filled = found.get("fill_count_fp")
                self._exchange_says_of_awaited(
                    coid, str(found.get("order_id") or ""), str(found.get("status") or ""), None if filled is None else count(filled)
                )
            elif self._was_never_booked(awaited, began):
                del self._fills_awaited[coid]
                self.store.update_unanswered_order(coid, exchange_order_id="", status="never_booked")
        self.store.commit()

    def _was_never_booked(self, awaited: _AwaitedFill, looked_up_from: float) -> bool:
        if awaited.since > looked_up_from - MAY_STILL_BOOK_S:
            return False
        awaited.times_not_found += 1
        if awaited.times_not_found < LOOKUPS_BEFORE_AN_ORDER_IS_GIVEN_UP:
            return False
        if self.cfg.shares_account or awaited.order.closing:
            return True
        positions_say_so = (
            self._exchange_positions is not None and awaited.since < self._exchange_positions_from - MAY_STILL_BOOK_S
        )
        order = awaited.order
        held = (self._account_positions or {}).get(order.ticker, 0.0)
        on_this_side = held > 0.0 if order.side == "yes" else held < 0.0
        return positions_say_so and not (on_this_side and abs(held) - self._recorded_contracts(order.ticker, order.side) > EPS)

    def _recorded_contracts(self, ticker: str, side: str) -> float:
        return max(0.0, self.net_positions.get(ticker, 0.0) * (1.0 if side == "yes" else -1.0))

    def _contracts_off_record(self) -> dict[str, float]:
        awaited: dict[tuple[str, str], float] = collections.defaultdict(float)
        for fill in self._fills_awaited.values():
            if not fill.order.closing:
                awaited[(fill.order.ticker, fill.order.side)] += fill.contracts
        off_record = {}
        for ticker, qty in (self._account_positions or {}).items():
            if self.cfg.shares_account and not self._is_crypto(ticker):
                continue
            side = "yes" if qty > 0.0 else "no"
            contracts = abs(qty) - self._recorded_contracts(ticker, side) - awaited[(ticker, side)]
            if contracts > EPS:
                off_record[ticker] = contracts
        return off_record

    def _markets_maybe_held(self) -> set[str]:
        return {fill.order.ticker for fill in self._fills_awaited.values()} | set(self._contracts_off_record())

    def _markets_closing_unanswered(self) -> set[str]:
        return {fill.order.ticker for fill in self._fills_awaited.values() if fill.order.closing}

    def _markets_not_to_open(self) -> set[str]:
        recorded = {t for t, qty in self.net_positions.items() if abs(qty) >= 0.5} if self.cfg.skip_held_markets else set()
        return recorded | self._markets_maybe_held()

    def _event_places_used(self, event_ticker: str) -> int:
        quoted = [o.ticker for o in self.live_orders.values() if o.engine == "wth" and not o.closing]
        return sum(t.rsplit("-", 1)[0] == event_ticker for t in (*quoted, *self._markets_not_to_open()))

    def _exchange_was_read(self) -> bool:
        if self._orders_were_read if self.cfg.shares_account else self._account_positions is not None:
            return True
        self.store.log_event("waits_for_first_read", {})
        self.store.commit()
        return False

    def _compare_positions(self) -> None:
        if self.cfg.shares_account or self._exchange_positions is None:
            self._position_difference = (None, None)
            return
        differences = [
            abs(self._exchange_positions.get(t, 0.0) - self.net_positions.get(t, 0.0))
            for t in {*self._exchange_positions, *self.net_positions}
            if not self._positions_may_miss_a_fill(t, self._positions_read_from)
        ]
        differences = [d for d in differences if d >= 0.5]
        self._position_difference = (len(differences), round(sum(differences), 2))
        off_record = {
            t: round(qty, 2)
            for t, qty in self._contracts_off_record().items()
            if not self._positions_may_miss_a_fill(t, self._positions_read_from)
        }
        if off_record != self._positions_off_record:
            self._positions_off_record = off_record
            self.store.log_event("position_off_record", off_record)

    def _keep_balances(self, balances: dict[int, float], read_from: float) -> None:
        if read_from >= self._shard_balances_from:
            self._shard_balances, self._shard_balances_from = balances, read_from
            self._fills_maybe_not_in_balances = self._fills_not_in_balances_yet()

    def _fills_not_in_balances_yet(self) -> list[tuple[float, int, float]]:
        oldest = self._shard_balances_from - MAY_STILL_BOOK_S
        return [fill for fill in self._fills_maybe_not_in_balances if fill[0] > oldest]

    def _room(self, shard: int) -> float:
        opening = [o for o in (*self.live_orders.values(), *self._being_sent.values()) if not o.closing]
        resting = sum(o.price * o.remaining for o in opening)
        resting_on_shard = sum(o.price * o.remaining for o in opening if o.exchange_index == shard)
        awaited = [(fill.order.exchange_index, fill.cost) for fill in self._fills_awaited.values()]
        filled = awaited + [(filled_shard, cost) for _, filled_shard, cost in self._fills_not_in_balances_yet()]
        filled_on_shard = sum(cost for filled_shard, cost in filled if filled_shard == shard)
        cash = self._shard_balances.get(shard, 0.0) - filled_on_shard - resting_on_shard - self.cfg.min_free_cash_usd
        bought = self._total_open_inventory_cost() + sum(cost for _, cost in awaited)
        budget = self.cfg.bankroll_usd - resting - bought
        if not self.cfg.shares_account or shard == self._shard_of(CRYPTO_SERIES[0]):
            budget -= MAX_CONTRACT_COST_USD * sum(self._contracts_off_record().values())
        return min(cash, budget)

    def _room_beside_crypto_quotes(self) -> float:
        resting = sum(o.price * o.remaining for o in (*self.live_orders.values(), *self._being_sent.values()) if not o.closing)
        return min(self._room(0), self._shard_balances.get(0, 0.0) - resting - self.cfg.min_free_cash_usd)

    def _record_fill_inventory(
        self, ticker: str, side: str, price: float, contracts: float, *, fee: float = 0.0, seconds_ago: float = 0.0
    ) -> None:
        self._last_fill_recorded_at[ticker] = time.monotonic()
        if self._is_crypto(ticker):
            self._holdings_are_unsure()
        prev = self.net_positions[ticker]
        delta = contracts if side == "yes" else -contracts
        nxt = prev + delta
        opened = contracts - (min(contracts, abs(prev)) if prev * delta < 0 else 0.0)
        if opened > 0.0:
            self._fills_maybe_not_in_balances.append(
                (time.monotonic() - seconds_ago, self._shard_of(ticker), price * opened + fee)
            )
        self.net_positions[ticker] = nxt
        if self._account_positions is not None:
            self._account_positions[ticker] = self._account_positions.get(ticker, 0.0) + delta
        if abs(nxt) < 0.5:
            self.open_inventory_cost.pop(ticker, None)
        elif (prev >= 0 and delta > 0) or (prev <= 0 and delta < 0):
            self.open_inventory_cost[ticker] = self.open_inventory_cost.get(ticker, 0.0) + price * contracts
        else:
            # Reducing position: scale remaining cost proportionally
            if abs(prev) > 1e-9:
                self.open_inventory_cost[ticker] = self.open_inventory_cost.get(ticker, 0.0) * (abs(nxt) / abs(prev))

    def _new_coid(self, engine: str) -> str:
        return f"{self.cfg.client_prefix}{engine}-{uuid.uuid4().hex[:12]}"

    async def _init_order_group(self) -> None:
        if self._shard_order_groups:
            self.order_group_id = self._shard_order_groups.get(0) or next(iter(self._shard_order_groups.values()))
            self.executor.order_group_id = self.order_group_id
            return
        try:
            resp = await self.executor.create_order_group(self.cfg.order_group_contracts_limit)
            gid = resp.get("order_group_id") or resp.get("id")
            if gid:
                self.order_group_id = str(gid)
                self._shard_order_groups[0] = self.order_group_id
                self.executor.order_group_id = self.order_group_id
                self.store.log_event(
                    "order_group_created",
                    {"order_group_id": self.order_group_id, "limit": self.cfg.order_group_contracts_limit},
                )
                self.store.commit()
        except Exception as exc:
            self.store.log_event("order_group_error", repr(exc))
            self.store.commit()

    async def _may_trade(self) -> bool:
        if self._open_missing_order_groups is None:
            return not self._halt_shutdown_done
        if self._halt_shutdown_done and not await self._cancel_tracked_orders_once():
            return False
        try:
            self._shard_order_groups = await self._open_missing_order_groups(
                self._shard_order_groups, lambda: self._stopping
            )
        except Exception as exc:
            self.store.log_event("order_group_error", repr(exc))
            self.store.commit()
        if self._stopping or not self._shard_order_groups:
            return False
        if not self._halt_shutdown_done:
            return True
        await self._init_order_group()
        self._halt_shutdown_done = False
        self.store.log_event("resumed", {"order_groups": self._shard_order_groups})
        self.store.commit()
        return True

    async def _run_fee_guard(self) -> bool:
        try:
            # Query production Kalshi series metadata so fee changes on live series are caught early
            async with AsyncKalshiExecutor() as prod_reader:
                violations = await prod_reader.check_maker_fee_guard(self.cfg.watched_zero_fee_series)
            self._fee_violations = violations
            self._fee_guard_ok = len(violations) == 0
            self.store.log_event(
                "fee_guard",
                {
                    "ok": self._fee_guard_ok,
                    "series_checked": len(self.cfg.watched_zero_fee_series),
                    "violations": [v.__dict__ for v in violations],
                },
            )
            self.store.commit()
            return True
        except Exception as exc:
            self.store.log_event("fee_guard_error", repr(exc))
            self.store.commit()
            return False
        finally:
            self._fee_guard_tried.set()

    async def _first_fee_check(self, stop_event: asyncio.Event) -> None:
        if self._fee_guard_ok:
            return
        waits = [asyncio.ensure_future(e.wait()) for e in (self._fee_guard_tried, stop_event)]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waits:
                w.cancel()

    def _refresh_balances_sync(self) -> dict[int, float]:
        bal = self.client.balance()
        out: dict[int, float] = {}
        for row in bal.get("balance_breakdown") or []:
            idx = int(row.get("exchange_index") or 0)
            out[idx] = dollars(row.get("balance"))
        if not out:
            out[0] = dollars(bal.get("balance_dollars") or (float(bal.get("balance") or 0) / 100.0))
        if bal.get("portfolio_value_dollars") is not None:
            self._exchange_portfolio_value_usd = dollars(bal.get("portfolio_value_dollars"))
        elif bal.get("portfolio_value") is not None:
            self._exchange_portfolio_value_usd = round(float(bal.get("portfolio_value")) / 100.0, 4)
        return out

    async def _place_live_order(
        self,
        *,
        engine: str,
        ticker: str,
        side: str,
        price: float,
        contracts: float,
        closing: bool = False,
        exchange_index: int = 0,
        index_id: str | None = None,
        spot_at_place: float = 0.0,
        delta_cancel_usd: float = math.inf,
        adverse_sign: int = 1,
        initial_queue_ahead: float = 0.0,
    ) -> _LiveOrder | None:
        if self._stopping or self._halt_shutdown_done:
            return None
        if not closing and self.risk_guard is not None and (
            self.risk_guard.halted_reason or self.risk_guard.consecutive_equity_breaches > 0
        ):
            return None
        og_id = self._shard_order_groups.get(exchange_index)
        if og_id is None:
            if self._needs_group_per_shard:
                return None
            og_id = self.order_group_id
        self._last_place_error_status = None
        if not closing and ticker in self._markets_maybe_held():
            self.store.log_event("market_may_be_held", {"engine": engine, "ticker": ticker})
            self.store.commit()
            return None
        room = self._room(exchange_index)
        if not closing and price * contracts > room + EPS:
            self.store.log_event(
                "order_over_limit",
                {"engine": engine, "ticker": ticker, "cost": round(price * contracts, 4), "room": round(room, 4)},
            )
            self.store.commit()
            return None
        coid = self._new_coid(engine)
        now_ts = time.time()
        exp_ts = int(now_ts + self.cfg.order_lease_s)
        req = OrderRequest.from_outcome_side(
            ticker=ticker,
            outcome_side=side,  # type: ignore[arg-type]
            count=contracts,
            price=price,
            client_order_id=coid,
            post_only=True,
            expiration_ts=exp_ts,
            order_group_id=og_id,
            exchange_index=exchange_index if exchange_index != 0 else None,
        )
        lo = self._being_sent[coid] = _LiveOrder(
            client_order_id=coid,
            exchange_order_id="",
            engine=engine,
            ticker=ticker,
            side=side,
            price=price,
            contracts=contracts,
            remaining=contracts,
            closing=closing,
            placed_ts=now_ts,
            expires_ts=float(exp_ts),
            exchange_index=exchange_index,
            index_id=index_id,
            spot_at_place=spot_at_place,
            delta_cancel_usd=delta_cancel_usd,
            adverse_sign=adverse_sign,
        )
        t0 = time.perf_counter()
        answered = self._unanswered_posts[coid] = asyncio.get_running_loop().create_future()
        try:
            resp = await self.executor.create_order(req)
        except Exception as exc:
            self._last_place_error_status = exc.status if isinstance(exc, KalshiError) else None
            self.store.log_event("order_rejected", {"engine": engine, "ticker": ticker, "side": side, "price": price, "err": (str(exc) or repr(exc))[:300]})
            self.store.commit()
            refused = isinstance(exc, OrderRateLimitError) or (isinstance(exc, KalshiError) and exc.status < 500)
            if not refused:
                if lo.remaining > EPS:
                    self._may_have_filled(lo, lo.remaining)
                self._recent_orders[coid] = lo
                self._record_order(lo, status="unanswered" if lo.remaining > EPS else "filled")
                self.store.commit()
            if refused or not self._stopping or lo.remaining <= EPS:
                return None
            resp = {"status": "unanswered"}
        finally:
            del self._unanswered_posts[coid], self._being_sent[coid]
            answered.set_result(None)
        rtt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        order_obj = resp.get("order") if isinstance(resp, dict) and isinstance(resp.get("order"), dict) else (resp if isinstance(resp, dict) else {})
        ex_id = str(order_obj.get("order_id") or "")
        status = str(order_obj.get("status") or "resting")
        self._place_rtts.append(rtt_ms)
        self.orders_placed += 1

        self._recent_orders[coid] = lo
        if len(self._recent_orders) > 512:
            oldest_k = next(iter(self._recent_orders))
            self._recent_orders.pop(oldest_k, None)
        if ex_id:
            self._remember_exchange_order(lo, ex_id)
        if lo.remaining <= EPS:
            self._record_order(lo, status="filled", place_rtt_ms=rtt_ms)
            self.store.commit()
            return lo
        self.live_orders[coid] = lo
        if engine == "lip":
            tq = TrackedQuote(
                client_order_id=coid,
                exchange_order_id=ex_id,
                ticker=ticker,
                family=self.shield.family_of(ticker),
                side=side,
                price=price,
                contracts=contracts,
                initial_queue_ahead=float(initial_queue_ahead),
                placed_ts=now_ts,
                closing=closing,
            )
            self.shield.register_quote(tq)
            if not closing:
                book = self.books.get(ticker)
                prog = self.shield._programs.get(ticker)
                if book is not None and prog is not None:
                    self.shield.accrual.update(tq, book, prog, self.shield.tick_for(ticker), now_ts)
        self._record_order(lo, status=status, place_rtt_ms=rtt_ms)
        self.store.commit()
        return lo

    def _record_order(self, lo: _LiveOrder, *, status: str, place_rtt_ms: float | None = None) -> None:
        self.store.upsert_order(
            client_order_id=lo.client_order_id,
            exchange_order_id=lo.exchange_order_id,
            engine=lo.engine,
            ticker=lo.ticker,
            side=lo.side,
            price=lo.price,
            contracts=lo.contracts,
            closing=lo.closing,
            status=status,
            placed_ts=lo.placed_ts,
            expires_ts=lo.expires_ts,
            place_rtt_ms=place_rtt_ms,
        )

    def _enqueue_cancel(self, coid: str, reason: str) -> None:
        if coid in self._pending_cancel_cids or coid not in self.live_orders:
            return
        self._pending_cancel_cids.add(coid)
        self._cancel_queue.put_nowait((coid, reason))

    def _forget_pending_cancel(self, coid: str) -> None:
        self._pending_cancel_cids.discard(coid)
        self._cancel_failures.pop(coid, None)

    def _retry_cancels(self, failed: Sequence[tuple[str, str]], error: str) -> None:
        """Queue failed cancels again after a backoff, until each order is gone.

        The order stays in `_pending_cancel_cids` meanwhile. That keeps its lease from
        being renewed, so it still expires by itself if no cancel ever gets through.
        """
        loop = asyncio.get_running_loop()
        retry_in_s: dict[str, float] = {}
        for coid, reason in failed:
            if coid not in self.live_orders:
                self._forget_pending_cancel(coid)
                continue
            failures = self._cancel_failures.get(coid, 0)
            self._cancel_failures[coid] = failures + 1
            delay = min(self.cfg.cancel_retry_max_s, self.cfg.cancel_retry_base_s * 2 ** min(failures, 10))
            loop.call_later(delay, self._cancel_queue.put_nowait, (coid, reason))
            retry_in_s[coid] = delay
        self.store.log_event("cancel_error", {"err": error[:300], "retry_in_s": retry_in_s})
        self.store.commit()

    async def _send_worker_cancels(
        self,
        items: Sequence[BatchCancelItem],
        coid_meta: Sequence[tuple[str, str]],
        *,
        unknown_end_cids: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        if not items:
            return
        t0 = time.perf_counter()
        refused: dict[str, str] = {}
        try:
            if len(items) == 1 and items[0].order_id:
                lo = self.live_orders.get(coid_meta[0][0])
                answer = await self.executor.cancel_order(
                    items[0].order_id,
                    market_ticker=lo.ticker if (lo is not None and lo.exchange_index) else None,
                    ignore_not_found=True,
                )
                was_resting = {items[0].order_id: count((answer or {}).get("reduced_by"))}
            else:
                answers = await self.executor.batch_cancel_orders(items)
                refused = refused_cancels(answers)
                was_resting = contracts_left_when_cancelled(answers)
            rtt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._cancel_rtts.append(rtt_ms)
            now_ts = time.time()
            still_open = [
                meta
                for item, meta in zip(items, coid_meta)
                if item.order_id in refused or ("" in refused and item.order_id not in was_resting)
            ]
            cancelled = [
                meta
                for item, meta in zip(items, coid_meta)
                if not (item.order_id in refused or ("" in refused and item.order_id not in was_resting))
            ]
            was_resting_by_cid = {
                coid: was_resting.get(item.order_id or coid, 0.0) for item, (coid, _) in zip(items, coid_meta)
            }
            closed_reasons: list[str] = []
            for coid, reason in cancelled:
                self._forget_pending_cancel(coid)
                lo = self.live_orders.pop(coid, None)
                if lo is None:
                    continue
                self._recently_closed_cids[coid] = now_ts
                its_end_is_unknown = coid in unknown_end_cids or coid in self._fills_awaited
                may_have_filled = was_resting_by_cid[coid] < lo.remaining - EPS
                if may_have_filled:
                    self._may_have_filled(lo, lo.remaining - was_resting_by_cid[coid])
                else:
                    self._fills_awaited.pop(coid, None)
                self.shield.remove_quote(coid, now=now_ts)
                self.orders_cancelled += 1
                closed_reasons.append(reason)
                self.store.mark_order_closed(
                    coid,
                    status="unanswered" if (its_end_is_unknown and may_have_filled) else "cancelled",
                    cancel_reason=reason,
                    cancel_rtt_ms=rtt_ms,
                    closed_ts=now_ts,
                )
            if closed_reasons:
                self.store.log_event(
                    "batch_cancel",
                    {"count": len(closed_reasons), "rtt_ms": rtt_ms, "reasons": closed_reasons},
                )
            self.store.commit()
        except Exception as exc:
            self._retry_cancels(coid_meta, repr(exc))
            return
        if still_open:
            self._retry_cancels(still_open, ", ".join(sorted(set(refused.values()))))

    async def _resolve_and_cancel_without_id(
        self, orders: Sequence[_LiveOrder], reasons: dict[str, str]
    ) -> None:
        try:
            resolved, unresolved, lookup_err = await self._resolve_orders_without_exchange_id(
                orders, reasons=reasons
            )
            if resolved:
                resolved_live = [
                    lo for lo in resolved if lo.client_order_id in self.live_orders and lo.exchange_order_id
                ]
                await self._send_worker_cancels(
                    [BatchCancelItem(order_id=lo.exchange_order_id, market_ticker=lo.ticker) for lo in resolved_live],
                    [(lo.client_order_id, reasons[lo.client_order_id]) for lo in resolved_live],
                    unknown_end_cids=set(reasons),
                )
            if unresolved:
                self._retry_cancels(
                    [(lo.client_order_id, reasons[lo.client_order_id]) for lo in unresolved],
                    lookup_err or "order_id_not_found_yet",
                )
        except Exception as exc:
            self._retry_cancels([(o.client_order_id, reasons[o.client_order_id]) for o in orders], repr(exc))

    async def _cancel_worker_loop(self, stop_event: asyncio.Event) -> None:
        """Coalesces simultaneous shield/delta cancels into single-RTT `batch_cancel_orders`."""
        bg_tasks: set[asyncio.Task[None]] = set()
        try:
            while not stop_event.is_set() or not self._cancel_queue.empty():
                try:
                    first = await asyncio.wait_for(self._cancel_queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                batch: list[tuple[str, str]] = [first]
                while len(batch) < 50:
                    try:
                        batch.append(self._cancel_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                items: list[BatchCancelItem] = []
                coid_meta: list[tuple[str, str]] = []
                without_id: list[_LiveOrder] = []
                without_id_reasons: dict[str, str] = {}
                for coid, reason in batch:
                    lo = self.live_orders.get(coid)
                    if lo is None:
                        self._forget_pending_cancel(coid)
                        continue
                    if lo.exchange_order_id:
                        items.append(BatchCancelItem(order_id=lo.exchange_order_id, market_ticker=lo.ticker))
                        coid_meta.append((coid, reason))
                    else:
                        if coid not in without_id_reasons:
                            without_id.append(lo)
                        without_id_reasons[coid] = reason
                if without_id:
                    task = asyncio.create_task(self._resolve_and_cancel_without_id(without_id, without_id_reasons))
                    bg_tasks.add(task)
                    task.add_done_callback(bg_tasks.discard)
                if items:
                    await self._send_worker_cancels(items, coid_meta)
        finally:
            for task in list(bg_tasks):
                task.cancel()
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    def _select_demo_lip_candidates_sync(self) -> list[tuple[str, str, float, float, float]]:
        """Select liquid exchange_index=0 Demo markets with NO-preference optimism-tax filter."""
        candidates: list[tuple[str, str, float, float, float]] = []
        seen: set[str] = set()
        for ev in self.client.events(status="open", with_nested_markets=True):
            for m in ev.get("markets") or []:
                if m.get("status") != "active" or int(m.get("exchange_index") or 0) != 0:
                    continue
                ticker = m.get("ticker") or ""
                if not ticker or ticker in seen:
                    continue
                yb = dollars(m.get("yes_bid_dollars"))
                ya = dollars(m.get("yes_ask_dollars"))
                if not (0.0 < yb < ya < 1.0):
                    continue
                spread = ya - yb
                if spread > 0.20:
                    continue
                if not is_market_quiet_for_entry(
                    m,
                    max_volume_24h=self.cfg.max_volume_24h,
                    max_day_move=self.cfg.max_day_move,
                    last_trade_ts=self._last_trade_ts.get(ticker),
                    min_quiet_s=self.cfg.min_entry_quiet_s,
                ):
                    continue
                picked = pick_engine1_side_with_optimism_tax(
                    yb,
                    ya,
                    min_bid_price=self.cfg.min_bid_price,
                    max_bid_price=self.cfg.max_bid_price,
                    prefer_no_side=self.cfg.prefer_no_side,
                    yes_yield_multiplier=self.cfg.yes_yield_multiplier,
                )
                if picked is None:
                    continue
                side, price = picked
                max_c = int(self.cfg.max_quote_usd / max(price, 0.01))
                qty = min(self.cfg.contracts_per_side, max_c)
                if qty < self.cfg.min_contracts:
                    continue
                score = (1.0 - spread) + (0.25 if side == "no" else 0.0)
                candidates.append((ticker, side, price, float(qty), score))
                seen.add(ticker)
            if len(candidates) >= 60:
                break
        candidates.sort(key=lambda x: -x[4])
        return candidates

    def _build_prod_lp_cfg(self) -> Any:
        return Config(
            {
                "enabled": True,
                "capital_fraction": 1.0,
                "contracts_per_side": self.cfg.contracts_per_side,
                "min_contracts": self.cfg.min_contracts,
                "max_at_risk_per_quote": self.cfg.max_quote_usd,
                "max_quotes": self.cfg.max_lp_quotes,
                "min_yield_day": self.cfg.lp_min_yield_day,
                "fill_prob_day": 0.18,
                "fill_return": [[0.15, -0.45], [0.50, -0.35], [0.85, -0.25], [1.01, 0.02]],
                "min_expected_payout": self.cfg.lp_min_expected_payout,
                "enter_after_cycles": 1,
                "offer_out_positions": True,
                "skip_held_markets": self.cfg.skip_held_markets,
                "keep_committed_while_accrued": True,
                "stay_until_payout": True,
                "exclude_categories": list(self.cfg.lp_exclude_categories),
                "exclude_families": list(self.cfg.lp_exclude_families),
                "min_bid_price": self.cfg.min_bid_price,
                "max_markets_per_family": self.cfg.lp_max_markets_per_family,
                "family_prefix_len": self.cfg.shield.family_prefix_len,
                "exchange_indexes": [0],
                "min_hours_to_close": self.cfg.lp_min_hours_to_close,
                "min_hours_left_in_program": self.cfg.lp_min_hours_left_in_program,
                "max_day_move": self.cfg.max_day_move,
                "max_volume_24h": self.cfg.max_volume_24h,
                "requote_ticks": 1,
            }
        )

    def _select_prod_lip_candidates_sync(
        self,
        accrual_entries: Sequence[tuple[float, str, float]] | None = None,
    ) -> tuple[dict[str, lp.Program], list[tuple[str, str, float, float, float, float]]]:
        programs = lp.load_programs(self.client)
        if not programs:
            return {}, []
        series = {s["ticker"]: s for s in self.client.series_list()}
        quotes: dict[str, catalog.Quote] = {}
        tickers_by_reward = sorted(programs.keys(), key=lambda t: -programs[t].reward_day)[:2000]
        for i in range(0, len(tickers_by_reward), 200):
            chunk = tickers_by_reward[i : i + 200]
            data = self.client.get("/markets", tickers=",".join(chunk), limit=len(chunk))
            for m in data.get("markets") or []:
                t = m.get("ticker", "")
                if t not in programs or m.get("status") not in ("active", "open"):
                    continue
                ev_t = m.get("event_ticker") or ""
                st = programs[t].series_ticker or ev_t.split("-", 1)[0]
                s_info = series.get(st) or {}
                ranges = [
                    (dollars(r.get("start")), dollars(r.get("end")), dollars(r.get("step")))
                    for r in (m.get("price_ranges") or [])
                ]
                quotes[t] = catalog.Quote(
                    ticker=t,
                    event_ticker=ev_t,
                    series_ticker=st,
                    category=s_info.get("category") or "",
                    fee_type=s_info.get("fee_type") or "quadratic",
                    fee_multiplier=float(s_info.get("fee_multiplier") or 1.0),
                    title=m.get("title") or "",
                    yes_sub_title=m.get("yes_sub_title") or "",
                    mutually_exclusive=False,
                    n_event_markets=1,
                    yes_bid=dollars(m.get("yes_bid_dollars")),
                    yes_ask=dollars(m.get("yes_ask_dollars")),
                    yes_bid_size=count(m.get("yes_bid_size_fp")),
                    yes_ask_size=count(m.get("yes_ask_size_fp")),
                    last_price=dollars(m.get("last_price_dollars")),
                    volume=count(m.get("volume_fp")),
                    volume_24h=count(m.get("volume_24h_fp")),
                    open_interest=count(m.get("open_interest_fp")),
                    open_ts=catalog.ts(m.get("open_time")),
                    close_ts=catalog.ts(m.get("close_time")),
                    expected_expiration_ts=catalog.ts(m.get("expected_expiration_time")),
                    can_close_early=bool(m.get("can_close_early")),
                    rules="",
                    price_ranges=ranges,
                    previous_price=catalog.day_ago_price(m),
                    exchange_index=int(m.get("exchange_index") or 0),
                )
        now_ts = time.time()
        lp_cfg = self._prod_lp_cfg
        entries = accrual_entries if accrual_entries is not None else tuple(self._lp_accrual_entries)
        period_accrued = compute_program_accruals(entries, programs)
        committed_tickers = {t for t, v in period_accrued.items() if v > 0.01}
        eligible = [
            t
            for t, p in programs.items()
            if t in quotes and not lp.market_reasons(p, quotes[t], lp_cfg, now_ts, committed=t in committed_tickers)
        ]
        if not eligible:
            return programs, []
        books = lp.fetch_books(self.client, sorted(eligible))
        held_map: dict[tuple[str, str], float] = {}
        for t, qty in self.net_positions.items():
            if qty >= 0.5:
                held_map[(t, "yes")] = qty
            elif qty <= -0.5:
                held_map[(t, "no")] = abs(qty)
        ranked = lp.rank(
            programs,
            quotes,
            books,
            lp_cfg,
            self.cfg.bankroll_usd,
            now_ts,
            accrued=period_accrued,
            committed=committed_tickers,
            held=held_map,
        )
        return programs, self._filter_prod_lip_ranked(ranked, now_ts)

    def _filter_prod_lip_ranked(
        self,
        ranked: Sequence[Any],
        now_ts: float,
    ) -> list[tuple[str, str, float, float, float, float]]:
        """Filter ranked production LIP candidates for quietness, side policy, and quote bounds."""
        lp_cfg = self._prod_lp_cfg
        out: list[tuple[str, str, float, float, float, float]] = []
        for sq in ranked:
            if sq.closing:
                continue
            last_tr = self._last_trade_ts.get(sq.ticker)
            if last_tr is not None and (now_ts - last_tr) < self.cfg.min_entry_quiet_s:
                continue
            net_y = sq.net_yield_day(lp_cfg)
            if sq.side == "yes":
                if self.cfg.lp_no_only:
                    continue
                if self.cfg.prefer_no_side:
                    if sq.price < self.cfg.lp_yes_min_price:
                        continue
                    if net_y < self.cfg.lp_min_yield_day * self.cfg.yes_yield_multiplier:
                        continue
            if sq.price < self.cfg.min_bid_price or sq.price > self.cfg.max_bid_price:
                continue
            max_c = int(self.cfg.max_quote_usd / max(sq.price, 0.01))
            qty = min(int(sq.contracts), self.cfg.contracts_per_side, max_c)
            if qty < self.cfg.min_contracts:
                continue
            score = net_y + (0.005 if sq.side == "no" else 0.0)
            out.append((sq.ticker, sq.side, round(sq.price, 4), float(qty), score, float(sq.queue_ahead)))
        out.sort(key=lambda x: -x[4])
        return out

    def _lp_family_counts(self, active_lp: Sequence[_LiveOrder]) -> dict[str, set[str]]:
        fam_counts: dict[str, set[str]] = collections.defaultdict(set)
        for o in active_lp:
            fam_counts[self.shield.family_of(o.ticker)].add(o.ticker)
        for t in {t for t, qty in self.net_positions.items() if abs(qty) >= 0.5} | self._markets_maybe_held():
            fam_counts[self.shield.family_of(t)].add(t)
        return fam_counts

    async def _lp_refresh_loop(self, main_ws: KalshiSBEStream, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                read_from = time.monotonic()
                balances = await asyncio.to_thread(self._refresh_balances_sync)
                self._keep_balances(balances, read_from)
                active_lp = [o for o in self.live_orders.values() if o.engine == "lip" and not o.closing]
                if len(active_lp) < self.cfg.max_lp_quotes and self._room_beside_crypto_quotes() >= 0.50 and self._exchange_was_read():
                    if self._allow_prod:
                        accrual_snap = tuple(self._lp_accrual_entries)
                        programs, cands = await asyncio.to_thread(
                            self._select_prod_lip_candidates_sync, accrual_snap
                        )
                        self._lp_active_programs = dict(programs)
                        for prog in programs.values():
                            self.shield.set_program(prog)
                    else:
                        demo_cands = await asyncio.to_thread(self._select_demo_lip_candidates_sync)
                        cands = [(t, s, p, q, sc, 0.0) for t, s, p, q, sc in demo_cands]
                    active_lp = [o for o in self.live_orders.values() if o.engine == "lip" and not o.closing]
                    held_tickers = {o.ticker for o in self.live_orders.values()} | self._markets_not_to_open()
                    fam_counts = self._lp_family_counts(active_lp)
                    new_tickers: list[str] = []
                    for ticker, side, price, qty, _, queue_ahead in cands:
                        if sum(1 for o in self.live_orders.values() if o.engine == "lip" and not o.closing) >= self.cfg.max_lp_quotes:
                            break
                        if (
                            ticker in held_tickers
                            or ticker in self._markets_not_to_open()
                            or any(o.ticker == ticker for o in (*self.live_orders.values(), *self._being_sent.values()))
                            or self.shield.is_ticker_cooling(ticker)
                            or self.shield.is_family_cooling(ticker)
                        ):
                            continue
                        fam = self.shield.family_of(ticker)
                        fam_counts[fam] |= {t for t in self._markets_maybe_held() if self.shield.family_of(t) == fam}
                        if self._allow_prod and ticker not in fam_counts[fam] and len(fam_counts[fam]) >= self.cfg.lp_max_markets_per_family:
                            continue
                        if price * qty > self._room_beside_crypto_quotes() + EPS:
                            continue
                        lo = await self._place_live_order(
                            engine="lip",
                            ticker=ticker,
                            side=side,
                            price=price,
                            contracts=qty,
                            closing=False,
                            exchange_index=0,
                            initial_queue_ahead=queue_ahead,
                        )
                        if lo is not None:
                            held_tickers.add(ticker)
                            fam_counts[fam].add(ticker)
                            if ticker not in self._subscribed_tickers:
                                new_tickers.append(ticker)
                        elif self._last_place_error_status in RETRY_STATUS:
                            break
                    if new_tickers and main_ws.connected:
                        await main_ws.subscribe(["orderbook_delta", "trade"], market_tickers=new_tickers)
                        self._subscribed_tickers.update(new_tickers)
            except Exception as exc:
                self.store.log_event("lp_refresh_error", repr(exc))
                self.store.commit()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.lp_refresh_s)

    def _believable_positions(self, ex_positions: dict[str, float] | None) -> dict[str, float] | None:
        if ex_positions:
            return ex_positions
        holds_something = any(abs(qty) >= 0.5 for qty in self.net_positions.values())
        if ex_positions is None or holds_something or self._exchange_portfolio_value_usd != 0.0:
            return None
        return ex_positions

    @staticmethod
    def _is_crypto(ticker: str) -> bool:
        return ticker.split("-", 1)[0] in CRYPTO_SERIES

    @classmethod
    def _shard_of(cls, ticker: str) -> int:
        return 2 if cls._is_crypto(ticker) else 0

    def _positions_for_crypto(self) -> dict[str, float] | None:
        known = self._exchange_positions
        if known is None or self._holdings_unsure_from >= self._exchange_positions_from - MAY_STILL_BOOK_S:
            self.store.log_event("crypto_waits_for_positions", {"last_read_usable": known is not None})
            self.store.commit()
            return None
        return known

    async def _crypto_loop(self, main_ws: KalshiSBEStream, stop_event: asyncio.Event) -> None:
        await self._first_fee_check(stop_event)
        while not stop_event.is_set():
            try:
                if not self._fee_guard_ok:
                    self.store.log_event("crypto_paused_fee_guard", {"violations": len(self._fee_violations)})
                    self.store.commit()
                else:
                    surfaces = await asyncio.to_thread(
                        crypto_pricer.scan_live_crypto,
                        self.client,
                        series_tickers=CRYPTO_SERIES,
                    )
                    ex_positions = self._positions_for_crypto()
                    if ex_positions is None:
                        surfaces, ex_positions = [], {}
                    active_cry = [o for o in self.live_orders.values() if o.engine == "cry"]
                    held = {o.ticker for o in self.live_orders.values()} | self._markets_not_to_open()
                    if self.cfg.skip_held_markets:
                        held |= {t for t, qty in ex_positions.items() if abs(qty) >= 0.5}
                    stop_this_pass = False
                    for surf in surfaces:
                        if stop_this_pass:
                            break
                        approved = filter_crypto_surface_with_replay_gates(
                            surf,
                            allowed_assets=self.cfg.crypto_assets,
                            min_rvol=self.cfg.crypto_min_rvol,
                            pin_max_tau_s=self.cfg.crypto_pin_max_tau_s,
                            pin_max_abs_z=self.cfg.crypto_pin_max_abs_z,
                            max_monotone_viol=self.cfg.crypto_max_monotone_viol,
                        )
                        for opp, side, price, dc_usd in approved:
                            if len(active_cry) >= self.cfg.crypto_max_quotes:
                                break
                            if opp.ticker in held:
                                continue
                            if self._positions_for_crypto() is None:
                                stop_this_pass = True
                                break
                            qty = float(min(self.cfg.contracts_per_side, max(1, int(self.cfg.max_quote_usd / price))))
                            room = self._room(2)
                            if price * qty > room:
                                self.store.log_event(
                                    "crypto_shard2_unfunded_skip",
                                    {
                                        "ticker": opp.ticker,
                                        "side": side,
                                        "price": price,
                                        "rvol": round(surf.realized_vol or 0.0, 3),
                                        "shard2_bal": self._shard_balances.get(2, 0.0),
                                        "deployable": round(room, 2),
                                    },
                                )
                                self.store.commit()
                                break
                            live_tick = self.cf_buffers[surf.index_id].latest()
                            spot = live_tick.price if live_tick else surf.spot
                            adverse_sign = -1 if side == "yes" else 1
                            lo = await self._place_live_order(
                                engine="cry",
                                ticker=opp.ticker,
                                side=side,
                                price=price,
                                contracts=qty,
                                exchange_index=2,
                                index_id=surf.index_id,
                                spot_at_place=spot,
                                delta_cancel_usd=dc_usd,
                                adverse_sign=adverse_sign,
                            )
                            if lo is not None:
                                active_cry.append(lo)
                                held.add(opp.ticker)
                                if opp.ticker not in self._subscribed_tickers and main_ws.connected:
                                    await main_ws.subscribe(["trade"], market_tickers=[opp.ticker])
                                    self._subscribed_tickers.add(opp.ticker)
                            elif self._last_place_error_status in RETRY_STATUS:
                                stop_this_pass = True
                                break
            except Exception as exc:
                self.store.log_event("crypto_loop_error", repr(exc))
                self.store.commit()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.crypto_refresh_s)

    def _cancel_stale_weather_orders(self, reports: Sequence[weather_anchor.WeatherEventReport]) -> int:
        """Cancel resting `wth` orders that fell behind top-of-book or past climate-day close."""
        sig_by_ticker: dict[str, tuple[weather_anchor.WeatherEventReport, weather_anchor.WeatherSignal]] = {}
        for rep in reports:
            for sig in rep.signals:
                sig_by_ticker[sig.ticker] = (rep, sig)
        cancelled = 0
        for lo in list(self.live_orders.values()):
            if lo.engine != "wth" or lo.closing or lo.client_order_id in self._pending_cancel_cids:
                continue
            pair = sig_by_ticker.get(lo.ticker)
            if pair is None:
                self._enqueue_cancel(lo.client_order_id, "wth_closed")
                cancelled += 1
                continue
            rep, sig = pair
            if rep.has_sensor_anomaly:
                self._enqueue_cancel(lo.client_order_id, "wth_sensor_anomaly")
                cancelled += 1
                continue
            if rep.remaining_hours <= 0.0:
                self._enqueue_cancel(lo.client_order_id, "wth_closed")
                cancelled += 1
                continue
            fav_best_bid = (
                sig.market_bid
                if lo.side == "yes"
                else (round(1.0 - sig.market_ask, 4) if 0.0 < sig.market_ask < 1.0 else 0.0)
            )
            if fav_best_bid > lo.price + 1e-9:
                self._enqueue_cancel(lo.client_order_id, "wth_behind_book")
                cancelled += 1
        return cancelled

    async def _weather_loop(self, main_ws: KalshiSBEStream, stop_event: asyncio.Event) -> None:
        """Engine 4 late-day ASOS weather maker execution on Kalshi Demo (shard 0)."""
        await self._first_fee_check(stop_event)
        while not stop_event.is_set():
            try:
                if not self._fee_guard_ok:
                    self.store.log_event("weather_paused_fee_guard", {"violations": len(self._fee_violations)})
                    self.store.commit()
                else:
                    reports = await asyncio.to_thread(
                        weather_anchor.scan_live_weather,
                        self.client,
                        series_tickers=self.cfg.weather_series,
                        include_lip=False,
                        cli_rounding_buffer_f=self.cfg.weather_cli_rounding_buffer_f,
                    )
                    if missing := weather_anchor.missing_forecasts(reports):
                        self.store.log_event("weather_forecast_missing", missing)
                        self.store.commit()
                    self._cancel_stale_weather_orders(reports)
                    cands = select_weather_execution_candidates(
                        reports,
                        max_remaining_hours=self.cfg.weather_max_remaining_hours,
                        open_max_remaining_hours=self.cfg.weather_open_max_remaining_hours,
                        min_ev=self.cfg.weather_min_ev,
                        min_bid=self.cfg.weather_min_bid,
                        max_bid=self.cfg.weather_max_bid,
                        max_market_disagreement=self.cfg.weather_max_market_disagreement,
                        max_ladder_disagreement=self.cfg.weather_max_ladder_disagreement,
                    )
                    self.weather_signals_evaluated += len(cands)
                    if not self._exchange_was_read():
                        cands = []
                    held_tickers = {o.ticker for o in self.live_orders.values()} | self._markets_not_to_open()
                    new_tickers: list[str] = []
                    for sig, side, price, ev in cands:
                        if sum(1 for o in self.live_orders.values() if o.engine == "wth" and not o.closing) >= self.cfg.weather_max_quotes:
                            break
                        if (
                            sig.ticker in held_tickers
                            or sig.ticker in self._markets_not_to_open()
                            or any(o.ticker == sig.ticker for o in (*self.live_orders.values(), *self._being_sent.values()))
                        ):
                            continue
                        if self._event_places_used(sig.event_ticker) >= self.cfg.weather_max_quotes_per_event:
                            continue
                        qty = float(min(self.cfg.contracts_per_side, int(self.cfg.max_quote_usd / max(price, 0.01))))
                        if qty < self.cfg.min_contracts or price * qty > self._room_beside_crypto_quotes() + EPS:
                            continue
                        lo = await self._place_live_order(
                            engine="wth",
                            ticker=sig.ticker,
                            side=side,
                            price=price,
                            contracts=qty,
                            closing=False,
                            exchange_index=0,
                        )
                        if lo is not None:
                            held_tickers.add(sig.ticker)
                            self.weather_orders_placed += 1
                            if sig.ticker not in self._subscribed_tickers:
                                new_tickers.append(sig.ticker)
                        elif self._last_place_error_status in RETRY_STATUS:
                            break
                    if new_tickers and main_ws.connected:
                        await main_ws.subscribe(["orderbook_delta", "trade"], market_tickers=new_tickers)
                        self._subscribed_tickers.update(new_tickers)
            except Exception as exc:
                self.store.log_event("weather_loop_error", repr(exc))
                self.store.commit()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.weather_refresh_s)

    async def _renew_due_leases_once(self, now_ts: float | None = None) -> int:
        """Extend leases for resting orders nearing expiry.

        Kalshi's V2 `/amend` expects `count` to be the order's *total* max fillable
        quantity (`filled + remaining == lo.contracts`), not `lo.remaining`; passing
        `lo.remaining` after a partial fill returns `400 invalid_amend_quantity_for_order`.
        Sending unchanged `lo.contracts` preserves queue priority.
        """
        ts = time.time() if now_ts is None else float(now_ts)
        renewed = 0
        for lo in list(self.live_orders.values()):
            if not lo.exchange_order_id or lo.client_order_id in self._pending_cancel_cids:
                continue
            if (lo.expires_ts - ts) <= self.cfg.lease_renew_before_s:
                new_exp = int(ts + self.cfg.order_lease_s)
                book_side = "bid" if lo.side == "yes" else "ask"
                yes_price = round(lo.price, 4) if lo.side == "yes" else round(1.0 - lo.price, 4)
                try:
                    await self.executor.extend_lease(
                        lo.exchange_order_id,
                        lo.ticker,
                        book_side,
                        lo.contracts,
                        yes_price,
                        new_exp,
                    )
                    lo.expires_ts = float(new_exp)
                    self.leases_renewed += 1
                    renewed += 1
                    self.store.update_order_expiry(lo.client_order_id, float(new_exp))
                    self.store.commit()
                except Exception as exc:
                    self.store.log_event(
                        "lease_renew_failed",
                        {"coid": lo.client_order_id, "ticker": lo.ticker, "err": (str(exc) or repr(exc))[:250]},
                    )
                    self.store.commit()
        return renewed

    async def _lease_renew_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self._renew_due_leases_once()
            except Exception as exc:
                self.store.log_event("lease_loop_error", repr(exc))
                self.store.commit()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.lease_check_s)

    def _reconcile_sync(
        self,
        min_fill_ts: int,
    ) -> tuple[set[str], dict[str, dict[str, Any]], dict[int, float], list[dict[str, Any]], dict[str, float]]:
        listing = [
            o
            for o in self.client.orders(status="resting")
            if (o.get("client_order_id") or "").startswith(self.cfg.client_prefix)
        ]
        ex_cids = {str(o["client_order_id"]) for o in listing}
        by_cid = {str(o["client_order_id"]): o for o in listing}
        bals = self._refresh_balances_sync()
        raw_fills = list(self.client.fills(min_ts=min_fill_ts)) if min_fill_ts > 0 else list(self.client.fills(limit=200))
        ex_positions: dict[str, float] | None = {}
        try:
            for pos in self.client.positions():
                t = str(pos.get("ticker") or "")
                if not t:
                    continue
                qty = float(pos.get("position_fp") if pos.get("position_fp") is not None else (pos.get("position") or 0.0))
                if abs(qty) > 1e-9:
                    ex_positions[t] = qty
        except Exception:
            ex_positions = None
        return ex_cids, by_cid, bals, raw_fills, ex_positions

    def _fetch_market_mids_sync(self, tickers: list[str]) -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        if not tickers:
            return out
        for i in range(0, len(tickers), 100):
            chunk = tickers[i : i + 100]
            try:
                data = self.client.get("/markets", tickers=",".join(chunk), limit=len(chunk))
            except Exception:
                continue
            for m in data.get("markets") or []:
                status = str(m.get("status") or "").lower()
                if status and status not in ("active", "open"):
                    continue
                t = str(m.get("ticker") or "")
                yb = dollars(m.get("yes_bid_dollars"))
                ya = dollars(m.get("yes_ask_dollars"))
                if t and 0.0 < yb < ya < 1.0:
                    out[t] = (yb, ya)
        return out

    @staticmethod
    def _is_hold_to_settlement(ticker: str) -> bool:
        upper = ticker.upper()
        return upper.startswith(
            ("KXHIGH", "KXLOW", "KXRAIN", "KXBTCD", "KXBTC-", "KXETHD", "KXETH-", "KXSOLD", "KXSOL-")
        )

    def _sync_settled_positions(self, ex_positions: dict[str, float] | None) -> None:
        empty_yet_worth_something = not ex_positions and self._exchange_portfolio_value_usd
        if ex_positions is None or empty_yet_worth_something:
            return
        closing = self._markets_closing_unanswered()
        for t in list(self.net_positions.keys()):
            if t in closing or self._positions_may_miss_a_fill(t, self._positions_read_from):
                continue
            if abs(self.net_positions[t]) >= 0.5 and abs(ex_positions.get(t, 0.0)) < 0.5:
                self.net_positions[t] = 0.0
                self.open_inventory_cost.pop(t, None)

    async def _unwind_open_inventory(self, ex_positions: dict[str, float] | None) -> None:
        """Place Feil-Nendel logit-space passive closing offers for open `sbe-*` LIP Demo positions."""
        if ex_positions is None:
            return
        self._sync_settled_positions(ex_positions)

        active_closing_orders = [o for o in self.live_orders.values() if o.closing]
        active_closing = {o.ticker for o in active_closing_orders} | self._markets_closing_unanswered()
        now_ts = time.time()

        need_close: list[tuple[str, str, float]] = []
        if len(active_closing) < self.cfg.max_closing_offers:
            for t, sbe_net in sorted(self.net_positions.items(), key=lambda kv: -abs(kv[1])):
                if len(active_closing) + len(need_close) >= self.cfg.max_closing_offers:
                    break
                if t in active_closing or abs(sbe_net) < self.cfg.min_contracts or self._is_hold_to_settlement(t):
                    continue
                last_fill = self._last_opening_fill_ts.get(t)
                if last_fill is not None and (now_ts - last_fill) < self.cfg.unwind_cooldown_s:
                    continue
                ex_net = ex_positions.get(t, 0.0)
                # Only unwind up to the exchange-confirmed same-side position
                if sbe_net > 0 and ex_net > 0:
                    qty = float(int(min(sbe_net, ex_net, self.cfg.contracts_per_side)))
                    if qty >= self.cfg.min_contracts:
                        need_close.append((t, "yes", qty))
                elif sbe_net < 0 and ex_net < 0:
                    qty = float(int(min(abs(sbe_net), abs(ex_net), self.cfg.contracts_per_side)))
                    if qty >= self.cfg.min_contracts:
                        need_close.append((t, "no", qty))

        fetch_tickers = sorted({t for t, _, _ in need_close} | active_closing)
        if not fetch_tickers:
            return
        mids = await asyncio.to_thread(self._fetch_market_mids_sync, fetch_tickers)
        # Cancel any resting closing offer that is now materially overpriced above the book
        # (e.g., if the market reverted in our favor after a sweep) so the next pass reprices cleanly.
        for lo in active_closing_orders:
            ba = mids.get(lo.ticker)
            if ba is None:
                continue
            yb, ya = ba
            opp_best_bid = yb if lo.side == "yes" else round(1.0 - ya, 4)
            reprice_cap = opp_best_bid + (self.cfg.close_max_improve_ticks + 1) * 0.01
            if lo.price > reprice_cap + 1e-9:
                self._enqueue_cancel(lo.client_order_id, "close_reprice")

        for t, held_side, qty in need_close:
            ba = mids.get(t)
            if ba is None:
                continue
            yb, ya = ba
            picked = compute_safe_closing_offer(
                yb,
                ya,
                held_side,
                qty,
                gamma=self.cfg.logit_gamma,
                max_spread=self.cfg.max_close_spread,
                max_improve_ticks=self.cfg.close_max_improve_ticks,
            )
            if picked is None:
                continue
            close_side, close_price = picked
            await self._place_live_order(
                engine="cls",
                ticker=t,
                side=close_side,
                price=close_price,
                contracts=qty,
                closing=True,
                exchange_index=0,
            )

    def _fully_filled_by(self, lo: _LiveOrder, contracts: float, now_ts: float) -> bool:
        lo.remaining = max(0.0, lo.remaining - contracts)
        if lo.remaining > EPS:
            self.shield.record_part_fill(lo.client_order_id, contracts, self.books.get(lo.ticker), now=now_ts)
            return False
        self.live_orders.pop(lo.client_order_id, None)
        self._recently_closed_cids[lo.client_order_id] = now_ts
        self.shield.remove_quote(lo.client_order_id, now=now_ts)
        return True

    async def _reconcile_once(self) -> None:
        await self._read_and_reconcile()
        await self._look_up_awaited_orders()

    async def _read_and_reconcile(self) -> None:
        min_ts = max(0, int(self._last_fill_sync_ts) - 120) if self._last_fill_sync_ts > 0 else 0
        if self._fills_awaited:
            min_ts = max(0, min(min_ts, int(min(fill.order.placed_ts for fill in self._fills_awaited.values())) - 120))
        pre_reconcile_cids = set(self.live_orders.keys())
        self._positions_read_from = time.monotonic()
        try:
            ex_cids, by_cid, bals, raw_fills, ex_positions = await asyncio.to_thread(self._reconcile_sync, min_ts)
        except Exception:
            self._exchange_positions = None
            raise
        self._keep_balances(bals, self._positions_read_from)
        self._exchange_positions = self._believable_positions(ex_positions)
        self._exchange_positions_from = self._positions_read_from
        now_ts = time.time()

        rest_synced_here = 0
        fully_filled_cids_this_pass: set[str] = set()
        for f in raw_fills:
            ex_oid = str(f.get("order_id") or "")
            if ex_oid not in self._known_ex_orders:
                continue
            fid = str(f.get("fill_id") or f.get("trade_id") or "")
            if not fid or fid in self._seen_fill_ids:
                continue
            meta = self._known_ex_orders[ex_oid]
            coid = str(meta["client_order_id"])
            engine = str(meta["engine"])
            ticker = str(f.get("ticker") or f.get("market_ticker") or meta["ticker"])
            side = str(f.get("outcome_side") or f.get("side") or meta["side"]).lower()
            qty = count(f.get("count_fp") or f.get("count"))
            if qty <= 0.0:
                continue
            side_price = dollars(f.get("yes_price_dollars")) if side == "yes" else dollars(f.get("no_price_dollars"))
            if side_price <= 0.0:
                side_price = float(meta["price"])
            fee_cost = dollars(f.get("fee_cost"))
            fts = float(f.get("ts") or now_ts)
            self._seen_fill_ids.add(fid)
            self.fills_received += 1
            self.fills_rest_synced += 1
            rest_synced_here += 1
            self._record_fill_inventory(
                ticker, side, side_price, qty, fee=fee_cost, seconds_ago=max(0.0, now_ts - fts)
            )
            self._awaited_fill_arrived(coid, qty)
            self.rfq_game_exposure.mark_held_by_market(ticker)
            self._last_any_fill_ts = max(self._last_any_fill_ts, now_ts, fts)
            if not bool(meta.get("closing")) and engine == "lip":
                self._last_opening_fill_ts[ticker] = max(self._last_opening_fill_ts.get(ticker, 0.0), fts)
            self.store.insert_fill(
                fill_id=fid,
                client_order_id=coid,
                exchange_order_id=ex_oid,
                engine=engine,
                ticker=ticker,
                side=side,
                price=side_price,
                contracts=qty,
                fee_cost=fee_cost,
                fill_ts=fts,
                source="rest_reconcile",
            )
            lo = self.live_orders.get(coid)
            filled = self.store.is_fully_filled(coid) if lo is None else self._fully_filled_by(lo, qty, now_ts)
            if filled:
                fully_filled_cids_this_pass.add(coid)
                self.store.mark_order_closed(coid, status="filled", cancel_reason="rest_fill_sync", closed_ts=fts)
        if rest_synced_here > 0:
            self.store.log_event(
                "rest_fill_sync",
                {
                    "fills_synced": rest_synced_here,
                    "open_inventory_usd": round(self._total_open_inventory_cost(), 2),
                },
                ts=now_ts,
            )
        self._last_fill_sync_ts = now_ts
        self._sync_settled_positions(ex_positions)
        if (positions := self._believable_positions(ex_positions)) is not None:
            self._account_positions = dict(positions)
        self._compare_positions()
        self._sync_rfq_held_settlements(ex_positions, now_ts)

        local_settled = {
            coid
            for coid, lo in self.live_orders.items()
            if (now_ts - lo.placed_ts) >= 15.0
            and (coid not in self._pending_cancel_cids or coid in self._cancel_failures)
        }
        stale_cids = local_settled - ex_cids
        for coid in stale_cids:
            lo = self.live_orders.pop(coid, None)
            self._recently_closed_cids[coid] = now_ts
            if lo is not None:
                self.shield.remove_quote(coid, now=now_ts)
                if coid not in fully_filled_cids_this_pass:
                    self._may_have_filled(lo, lo.remaining)
                    self.store.mark_order_closed(
                        coid, status="closed_on_exchange", cancel_reason="reconcile_sync", closed_ts=now_ts
                    )
        # Exclude orders that were legitimately resting when _reconcile_sync began or closed
        # by our own cancel/fill path within the last 15s (HTTP snapshot race window).
        grace_closed = {
            cid for cid, ts in list(self._recently_closed_cids.items()) if (now_ts - ts) <= 15.0
        }
        for cid, ts in list(self._recently_closed_cids.items()):
            if (now_ts - ts) > 30.0:
                self._recently_closed_cids.pop(cid, None)
        orphan_cids = ex_cids - set(self.live_orders.keys()) - grace_closed - pre_reconcile_cids
        if stale_cids or orphan_cids:
            self._holdings_are_unsure()
        self._orphans_to_cancel = {coid: by_cid[coid] for coid in orphan_cids if by_cid[coid].get("order_id")}
        self._orders_were_read = True
        for coid, o in list(self._orphans_to_cancel.items()):
            if self._stopping:
                break
            with contextlib.suppress(Exception):
                await self.executor.cancel_order(
                    str(o["order_id"]),
                    market_ticker=o.get("ticker") if o.get("exchange_index") else None,
                    ignore_not_found=True,
                )
                self._orphans_to_cancel.pop(coid, None)
        self.last_drift = len(orphan_cids)
        self.store.insert_reconcile(
            ts=now_ts,
            local_resting=len(self.live_orders),
            exchange_resting=len(ex_cids),
            orphans=len(orphan_cids),
            stale=len(stale_cids),
            balance_usd=bals.get(0, 0.0),
            shard2_balance_usd=bals.get(2, 0.0),
            order_group_id=self.order_group_id,
        )
        self.store.commit()
        if self.risk_guard is not None:
            positions_marked = (
                self._exchange_portfolio_value_usd
                if self._exchange_portfolio_value_usd is not None
                else self._total_open_inventory_cost()
            )
            recent_fill_age = now_ts - self._last_any_fill_ts if self._last_any_fill_ts > 0.0 else 1e9
            recent_fill_lag = recent_fill_age <= 90.0
            reason = self.risk_guard.evaluate_equity(
                shard0_cash_usd=bals.get(0, 0.0),
                shard2_cash_usd=bals.get(2, 0.0),
                positions_marked_usd=positions_marked,
                now_ts=now_ts,
                allow_single_tick_confirmation=recent_fill_lag,
            )
            if not reason and self.risk_guard.consecutive_equity_breaches > 0:
                self.store.log_event(
                    "equity_breach_confirming",
                    {
                        "cash_usd": round(bals.get(0, 0.0) + bals.get(2, 0.0), 4),
                        "positions_marked_usd": round(positions_marked, 4),
                        "recent_fill_age_s": round(recent_fill_age, 2),
                        "streak": self.risk_guard.consecutive_equity_breaches,
                    },
                    ts=now_ts,
                )
                self.store.commit()
            if not reason:
                reason = self.risk_guard.record_reconcile_drift(self.last_drift, ts=now_ts)
            if reason:
                if not self._halt_shutdown_done or self.live_orders or self._shard_order_groups or self.order_group_id:
                    self.store.log_event("risk_halt", {"reason": reason}, ts=now_ts)
                    self.store.commit()
                    self._halt_shutdown_done = True
                    await self.shutdown_own_orders()
                return
        if not await self._may_trade():
            return
        await self._unwind_open_inventory(ex_positions)

    async def _reconcile_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.reconcile_s)
            if stop_event.is_set():
                break
            try:
                await self._reconcile_once()
            except Exception as exc:
                self.store.log_event("reconcile_error", repr(exc))
                self.store.commit()

    async def _fee_guard_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            checked = await self._run_fee_guard()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.fee_guard_s if checked else FEE_GUARD_RETRY_S)

    def handle_main_event(self, item: sbe.SBEEvent | ControlMessage) -> None:
        now_ts = time.time()
        if isinstance(item, ControlMessage):
            if item.type in ("error", "unsubscribed"):
                self.store.log_event(
                    f"main_ws_{item.type}",
                    {"sid": item.sid, "id": item.id, "msg": item.msg},
                    ts=now_ts,
                )
                self.store.commit()
            return
        self.events_total += 1

        if isinstance(item, sbe.OrderbookSnapshot):
            book = self.books.get(item.market_ticker)
            if book is not None:
                actions = self.shield.on_snapshot(item, book, now=now_ts)
                for act in actions:
                    if isinstance(act, (CancelAction, RequoteAction)):
                        self._enqueue_cancel(act.client_order_id, act.reason)

        elif isinstance(item, sbe.OrderbookDelta):
            book = self.books.get(item.market_ticker)
            if book is not None:
                actions = self.shield.on_delta(item, book, now=now_ts)
                for act in actions:
                    if isinstance(act, (CancelAction, RequoteAction)):
                        self._enqueue_cancel(act.client_order_id, act.reason)

        elif isinstance(item, sbe.TradeEvent):
            self._last_trade_ts[item.market_ticker] = now_ts
            book = self.books.get(item.market_ticker)
            if book is not None:
                actions = self.shield.on_trade(item, book, now=now_ts)
                for act in actions:
                    if isinstance(act, (CancelAction, RequoteAction)):
                        self._enqueue_cancel(act.client_order_id, act.reason)

        elif isinstance(item, sbe.FillEvent):
            coid = item.client_order_id or self.by_exchange_id.get(item.order_id, "")
            if not coid.startswith(self.cfg.client_prefix):
                return
            lo = self.live_orders.get(coid) or self._being_sent.get(coid) or self._recent_orders.get(coid)
            if lo is None and coid in self._fills_awaited:
                lo = self._fills_awaited[coid].order
            if lo is not None and not lo.exchange_order_id and item.order_id:
                self._remember_exchange_order(lo, item.order_id)
            engine = lo.engine if lo else self._known_ex_orders.get(item.order_id, {}).get("engine", "unknown")
            side = (item.purchased_side or (lo.side if lo else "yes")).lower()
            side_price = item.yes_price if side == "yes" else round(1.0 - item.yes_price, 4)
            fid = item.trade_id or f"sbe-{uuid.uuid4().hex[:12]}"
            if fid in self._seen_fill_ids:
                return
            self._seen_fill_ids.add(fid)
            self.fills_received += 1
            self._record_fill_inventory(item.market_ticker, side, side_price, item.count, fee=item.fee_cost)
            self._awaited_fill_arrived(coid, item.count)
            self.rfq_game_exposure.mark_held_by_market(item.market_ticker)
            self._last_any_fill_ts = max(self._last_any_fill_ts, now_ts)
            self.store.insert_fill(
                fill_id=fid,
                client_order_id=coid,
                exchange_order_id=item.order_id,
                engine=engine,
                ticker=item.market_ticker,
                side=side,
                price=side_price,
                contracts=item.count,
                fee_cost=item.fee_cost,
                fill_ts=now_ts,
                source="sbe_fill",
            )
            if lo is not None:
                if self._fully_filled_by(lo, item.count, now_ts):
                    self.store.mark_order_closed(coid, status="filled", closed_ts=now_ts)
                # Defer LIP unwind to `_unwind_open_inventory()` after `unwind_cooldown_s`
                # so passive market makers refill post-sweep air pockets instead of fire-selling
                # off a blown-out book 0.6ms after an adverse sweep.
                if not lo.closing and lo.engine == "lip":
                    self._last_opening_fill_ts[item.market_ticker] = now_ts
            self.store.commit()

        elif isinstance(item, sbe.UserOrderEvent):
            coid = item.client_order_id or self.by_exchange_id.get(item.order_id, "")
            if not coid.startswith(self.cfg.client_prefix):
                return
            if item.status.lower() in ("canceled", "cancelled", "executed", "expired"):
                lo = self.live_orders.pop(coid, None)
                self._recently_closed_cids[coid] = now_ts
                self._exchange_says_of_awaited(coid, item.order_id, item.status, item.fill_count)
                if lo is not None:
                    unrecorded = item.fill_count - (lo.contracts - lo.remaining)
                    if unrecorded > EPS:
                        self._may_have_filled(lo, unrecorded)
                    self.shield.remove_quote(coid, now=now_ts)
                    self.store.mark_order_closed(coid, status=item.status.lower(), closed_ts=now_ts)
                self.store.commit()

        elif isinstance(item, sbe.OrderGroupUpdateEvent):
            self.store.log_event(
                "order_group_update",
                {"event_type": item.event_type, "order_group_id": item.order_group_id},
                ts=now_ts,
            )
            self.store.commit()

        elif isinstance(item, sbe.RfqCreatedEvent):
            self.rfq_evaluated += 1

        elif isinstance(item, sbe.RfqDeletedEvent):
            self.rfq_game_exposure.release_unfilled(item.rfq_id)

        elif isinstance(item, sbe.QuoteExecutedEvent):
            self.rfq_game_exposure.mark_held(item.rfq_id)

    def handle_feed_event(self, item: sbe.SBEEvent | ControlMessage) -> None:
        if isinstance(item, ControlMessage):
            if item.type in ("error", "unsubscribed"):
                self.store.log_event(
                    f"feeds_ws_{item.type}",
                    {"sid": item.sid, "id": item.id, "msg": item.msg},
                    ts=time.time(),
                )
                self.store.commit()
            return
        if not isinstance(item, sbe.CfBenchmarks5HzEvent):
            return
        self.events_total += 1
        idx = item.index_id
        if idx not in self.cf_buffers or item.value_usd <= 0.0:
            return
        ts = item.received_at_ms / 1000.0 if item.received_at_ms else time.time()
        self.cf_buffers[idx].push(ts, item.value_usd)
        # Sub-second adverse delta cancel for any resting Engine 3 orders on this index
        for coid, lo in list(self.live_orders.items()):
            if lo.engine != "cry" or lo.index_id != idx:
                continue
            adverse_move = lo.adverse_sign * (item.value_usd - lo.spot_at_place)
            if adverse_move >= lo.delta_cancel_usd:
                self._enqueue_cancel(coid, "delta_cancel")

    async def _run_main_stream(self, main_ws: KalshiSBEStream, stop_event: asyncio.Event) -> None:
        attempt = 0
        while not stop_event.is_set():
            try:
                async with main_ws:
                    attempt = 0
                    self._subscribed_tickers.clear()
                    base_channels = ["fill", "user_orders", "market_positions", "order_group_updates"]
                    if self.cfg.enable_rfq:
                        base_channels.append("communications")
                    await main_ws.subscribe(base_channels)
                    tickers = sorted({o.ticker for o in self.live_orders.values()})
                    if tickers:
                        await main_ws.subscribe(["orderbook_delta", "trade"], market_tickers=tickers)
                        self._subscribed_tickers.update(tickers)
                    async for item in main_ws:
                        self.handle_main_event(item)
                        if stop_event.is_set():
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.store.log_event("main_ws_error", repr(exc))
                self.store.commit()
            delay = min(30.0, 1.0 * (2 ** min(attempt, 5)))
            attempt += 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)

    async def _run_feeds_stream(self, feeds_ws: KalshiSBEStream, stop_event: asyncio.Event) -> None:
        attempt = 0
        while not stop_event.is_set():
            try:
                async with feeds_ws:
                    attempt = 0
                    await feeds_ws.subscribe(
                        ["cfbenchmarks_value_5hz"],
                        index_ids=["BRTI", "ETHUSD_RTI", "SOLUSD_RTI"],
                    )
                    async for item in feeds_ws:
                        self.handle_feed_event(item)
                        if stop_event.is_set():
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.store.log_event("feeds_ws_error", repr(exc))
                self.store.commit()
            delay = min(30.0, 1.0 * (2 ** min(attempt, 5)))
            attempt += 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)

    def heartbeat_dict(self) -> dict[str, Any]:
        p_rtts = sorted(self._place_rtts)
        c_rtts = sorted(self._cancel_rtts)
        return {
            "ts": round(time.time(), 2),
            "uptime_s": round(time.time() - self.started_ts, 1),
            "events_total": self.events_total,
            "resting": len(self.live_orders),
            "placed": self.orders_placed,
            "cancelled": self.orders_cancelled,
            "fills": self.fills_received,
            "fills_rest_synced": self.fills_rest_synced,
            "open_inventory_usd": round(self._total_open_inventory_cost(), 2),
            "leases_renewed": self.leases_renewed,
            "rfqs_seen": self.rfq_evaluated,
            "rfqs_game_capped": self.rfq_game_capped,
            "rfq_game_exposure_games": len(self.rfq_game_exposure.active_games()),
            "rfq_game_exposure_max_usd": round(self.rfq_game_exposure.max_game_exposure_usd(), 4),
            "weather_signals": self.weather_signals_evaluated,
            "weather_placed": self.weather_orders_placed,
            "main_idle_reconnects": self._main_ws.idle_reconnects if self._main_ws else 0,
            "feeds_idle_reconnects": self._feeds_ws.idle_reconnects if self._feeds_ws else 0,
            "main_unsolicited_resubs": self._main_ws.unsolicited_resubscribes if self._main_ws else 0,
            "feeds_unsolicited_resubs": self._feeds_ws.unsolicited_resubscribes if self._feeds_ws else 0,
            "place_rtt_p50_ms": p_rtts[len(p_rtts) // 2] if p_rtts else None,
            "cancel_rtt_p50_ms": c_rtts[len(c_rtts) // 2] if c_rtts else None,
            "fee_guard_ok": self._fee_guard_ok,
            "last_drift": self.last_drift,
            "position_diff_markets": self._position_difference[0],
            "position_diff_contracts": self._position_difference[1],
            "shard0_bal": self._shard_balances.get(0, 0.0),
            "shard2_bal": self._shard_balances.get(2, 0.0),
            "exchange_portfolio_value_usd": self._exchange_portfolio_value_usd,
            "lp_accrued_est_usd": round(sum(self._last_accrued_by_ticker.values()), 4),
            "lp_payable_mkts": sum(1 for v in self._last_accrued_by_ticker.values() if v >= 1.0),
            "lp_period_payable_mkts": sum(
                1 for v in compute_program_accruals(self._lp_accrual_entries, self._lp_active_programs).values() if v >= 1.0
            ),
            "order_group_id": self.order_group_id,
        }

    def flush_accruals(self, now_ts: float | None = None) -> tuple[float, int]:
        ts = time.time() if now_ts is None else float(now_ts)
        active_lp_cids = [coid for coid, lo in self.live_orders.items() if lo.engine == "lip" and not lo.closing]
        for coid in active_lp_cids:
            self.shield.accrual.flush(coid, ts)
        snaps = self.shield.accrual.snapshots_by_ticker()
        wrote = False
        for ticker, sess_usd in snaps.items():
            total_usd = self._base_accrued_by_ticker.get(ticker, 0.0) + sess_usd
            prev = self._last_accrued_by_ticker.get(ticker, 0.0)
            delta = total_usd - prev
            if delta > 1e-6:
                self.store.insert_lp_accrual(ts, ticker, total_usd, delta, len(active_lp_cids))
                self._last_accrued_by_ticker[ticker] = total_usd
                self._lp_accrual_entries.append((ts, ticker, delta))
                wrote = True
        if wrote:
            cutoff = ts - 14.0 * 86400.0
            if self._lp_accrual_entries and self._lp_accrual_entries[0][0] < cutoff:
                self._lp_accrual_entries = [e for e in self._lp_accrual_entries if e[0] >= cutoff]
            self.store.commit()
        total_est = round(sum(self._last_accrued_by_ticker.values()), 4)
        payable_cnt = sum(1 for v in self._last_accrued_by_ticker.values() if v >= 1.0)
        return total_est, payable_cnt

    async def _heartbeat_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.heartbeat_s)
            self.flush_accruals()
            print(json.dumps({"sbe_demo_heartbeat": self.heartbeat_dict()}), flush=True)

    def _own_group_ids(self) -> set[str]:
        gids = set(self._shard_order_groups.values())
        if self.order_group_id:
            gids.add(self.order_group_id)
        return gids

    async def _delete_order_groups(self) -> None:
        for gid in self._own_group_ids():
            with contextlib.suppress(Exception):
                await self.executor.delete_order_group(gid, ignore_not_found=True)
        self._shard_order_groups.clear()
        self.order_group_id = None
        self.executor.order_group_id = None

    async def shutdown_own_orders(self) -> None:
        """Cancel ONLY our own prefixed orders / owned order groups. An unconfirmed order stays tracked for the next try."""
        await self._delete_order_groups()
        await self._cancel_tracked_orders_once()

    async def _batch_cancel_known_orders(
        self, sent: Sequence[_LiveOrder], *, unknown_end_cids: set[str] | frozenset[str] = frozenset()
    ) -> None:
        if not sent:
            return
        try:
            result = await self.executor.batch_cancel_orders(
                [BatchCancelItem(order_id=o.exchange_order_id, market_ticker=o.ticker) for o in sent]
            )
        except Exception as exc:
            self.store.log_event("cancel_error", {"err": repr(exc)[:300], "orders": len(sent)})
            return
        self.flush_accruals()
        now_ts = time.time()
        refused, left = refused_cancels(result), contracts_left_when_cancelled(result)
        if refused:
            self.store.log_event("cancel_error", {"err": ", ".join(sorted(set(refused.values()))), "orders": len(refused)})
        for o in sent:
            if o.exchange_order_id in refused or ("" in refused and o.exchange_order_id not in left):
                continue
            self._forget_pending_cancel(o.client_order_id)
            if self.live_orders.pop(o.client_order_id, None) is not None:
                self._recently_closed_cids[o.client_order_id] = now_ts
                self.shield.remove_quote(o.client_order_id, now=now_ts)
                its_end_is_unknown = o.client_order_id in unknown_end_cids or o.client_order_id in self._fills_awaited
                cancelled_contracts = left.get(o.exchange_order_id, left.get(o.client_order_id, 0.0))
                its_fill_may_be_missing = its_end_is_unknown and cancelled_contracts < o.remaining - EPS
                if its_fill_may_be_missing:
                    if o.client_order_id not in self._fills_awaited:
                        self._may_have_filled(o, max(0.0, o.remaining - cancelled_contracts))
                else:
                    self._fills_awaited.pop(o.client_order_id, None)
                self.store.mark_order_closed(
                    o.client_order_id,
                    status="unanswered" if its_fill_may_be_missing else "cancelled",
                    cancel_reason="shutdown",
                    closed_ts=now_ts,
                )
        self.store.commit()

    async def _cancel_tracked_orders_once(self) -> bool:
        orders = list(self.live_orders.values())
        self._pending_cancel_cids.update(o.client_order_id for o in orders)
        known = [o for o in orders if o.exchange_order_id]
        unanswered = [o for o in orders if not o.exchange_order_id]
        resolved: list[_LiveOrder] = []
        if known and unanswered:
            _, (resolved, _, _) = await asyncio.gather(
                self._batch_cancel_known_orders(known),
                self._resolve_orders_without_exchange_id(unanswered, default_reason="shutdown"),
            )
        elif known:
            await self._batch_cancel_known_orders(known)
        elif unanswered:
            resolved, _, _ = await self._resolve_orders_without_exchange_id(unanswered, default_reason="shutdown")
        if resolved:
            resolved_live = [o for o in resolved if o.client_order_id in self.live_orders and o.exchange_order_id]
            await self._batch_cancel_known_orders(
                resolved_live, unknown_end_cids={o.client_order_id for o in unanswered}
            )
        self.flush_accruals()
        self.store.commit()
        return not self.live_orders and not self._unanswered_posts

    def _track_orders_the_ledger_lists(self) -> None:
        listed = [r for r in self.store.orders_left_resting(time.time()) if r["client_order_id"] not in self.live_orders]
        if self._orders_were_read:
            listed = [r for r in listed if r["status"] == "unanswered"]
        else:
            self.store.log_event("stop_before_orders_were_read", {"left_by_last_run": len(listed)})
            self.store.commit()
        for r in listed:
            awaited = self._fills_awaited.get(r["client_order_id"])
            self.live_orders[r["client_order_id"]] = awaited.order if awaited else _LiveOrder.from_ledger(r)

    def _track_orphans(self) -> None:
        now_ts = time.time()
        for coid, o in self._orphans_to_cancel.items():
            self.live_orders[coid] = _LiveOrder(
                client_order_id=coid,
                exchange_order_id=str(o["order_id"]),
                engine="orphan",
                ticker=str(o.get("ticker") or ""),
                side=str(o.get("side") or ""),
                price=0.0,
                contracts=0.0,
                remaining=0.0,
                closing=True,
                placed_ts=now_ts,
                expires_ts=now_ts + self.cfg.order_lease_s,
                exchange_index=int(o.get("exchange_index") or 0),
            )
        self._orphans_to_cancel = {}

    async def _cancel_tracked_orders_until(self, deadline: float) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout_at(deadline):
                while not await self._cancel_tracked_orders_once():
                    if self._unanswered_posts:
                        await asyncio.wait(self._unanswered_posts.values(), timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
                    else:
                        await asyncio.sleep(1.0)

    async def _cancel_then_end_tasks(self, tasks: Sequence[asyncio.Task[Any]]) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        triggers = asyncio.gather(
            *(self.executor.trigger_order_group(gid) for gid in self._own_group_ids()), return_exceptions=True
        )
        try:
            await self._cancel_tracked_orders_until(started + MAX_STOP_CANCEL_S)
        finally:
            _, late = await asyncio.wait([*tasks, triggers], timeout=max(0.0, started + MAX_STOP_READ_WAIT_S - loop.time()))
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)
        self._track_orphans()
        await self._cancel_tracked_orders_until(started + MAX_STOP_CANCEL_S)
        if self.live_orders or self._unanswered_posts:
            self.store.log_event(
                "stop_unconfirmed",
                {
                    "resting": len(self.live_orders),
                    "last_expiry_ts": max((o.expires_ts for o in self.live_orders.values()), default=None),
                    "unanswered": list(self._unanswered_posts),
                    "orders": list(self.live_orders),
                },
            )
            self.store.commit()

    async def run(self) -> dict[str, Any]:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        loop.set_default_executor(_DaemonThreadExecutor())
        ws_env = "prod" if self._allow_prod else "demo"
        main_ws = KalshiSBEStream(
            self.client,
            env=ws_env,
            endpoint="external-api-ws",
            book_manager=self.books,
            idle_timeout_s=self.cfg.ws_idle_timeout_s,
        )
        feeds_ws = KalshiSBEStream(
            self.client,
            env=ws_env,
            endpoint="external-feeds",
            idle_timeout_s=self.cfg.ws_idle_timeout_s,
        )
        self._main_ws = main_ws
        self._feeds_ws = feeds_ws

        tasks: list[asyncio.Task[None]] = []
        installed_sigs: list[signal.Signals] = []
        winding_down: list[asyncio.Task[None]] = []

        def _request_graceful_stop() -> None:
            if not stop_event.is_set():
                self._stopping = True
                stop_event.set()
                self._track_orders_the_ledger_lists()
                winding_down.append(asyncio.create_task(self._cancel_then_end_tasks(tasks)))
                asyncio.create_task(main_ws.close())
                asyncio.create_task(feeds_ws.close())

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _request_graceful_stop)
                installed_sigs.append(sig)
            except (NotImplementedError, RuntimeError):
                pass

        async def _start_up() -> None:
            if self._open_missing_order_groups is not None:
                self._shard_order_groups = await self._open_missing_order_groups(
                    self._shard_order_groups, lambda: self._stopping
                )
            if self._shard_order_groups or not self._stopping:
                await self._init_order_group()
            with contextlib.suppress(Exception):
                await self._reconcile_once()

        async def _timer() -> None:
            if self.cfg.duration_s is not None:
                await asyncio.sleep(self.cfg.duration_s)
                _request_graceful_stop()

        try:
            starting = asyncio.create_task(_start_up())
            tasks.append(starting)
            await asyncio.wait([starting])
            if not starting.cancelled():
                starting.result()
            if not stop_event.is_set():
                tasks[:] = [
                    asyncio.create_task(self._run_main_stream(main_ws, stop_event)),
                    asyncio.create_task(self._cancel_worker_loop(stop_event)),
                    asyncio.create_task(self._fee_guard_loop(stop_event)),
                    asyncio.create_task(self._lease_renew_loop(stop_event)),
                    asyncio.create_task(self._reconcile_loop(stop_event)),
                    asyncio.create_task(self._heartbeat_loop(stop_event)),
                ]
                if self.cfg.enable_crypto:
                    tasks.append(asyncio.create_task(self._run_feeds_stream(feeds_ws, stop_event)))
                if self.cfg.enable_lip:
                    tasks.append(asyncio.create_task(self._lp_refresh_loop(main_ws, stop_event)))
                if self.cfg.enable_crypto:
                    tasks.append(asyncio.create_task(self._crypto_loop(main_ws, stop_event)))
                if self.cfg.enable_weather:
                    tasks.append(asyncio.create_task(self._weather_loop(main_ws, stop_event)))
                if self.cfg.duration_s is not None:
                    tasks.append(asyncio.create_task(_timer()))
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            _request_graceful_stop()
            await asyncio.gather(*winding_down, return_exceptions=True)
            for sig in installed_sigs:
                with contextlib.suppress(Exception):
                    loop.remove_signal_handler(sig)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(MAX_STOP_CANCEL_S):
                    await self._delete_order_groups()
                    await self._cancel_tracked_orders_once()
            hb = self.heartbeat_dict()
            print(json.dumps({"sbe_demo_shutdown": hb}), flush=True)
            await self.executor.aclose()
            self.client.close()
            self.store.close()
        return hb


def sbe_demo_status(db_path: str | Path = DEFAULT_DEMO_DB) -> dict[str, Any]:
    path = Path(db_path)
    if not path.exists():
        return {"error": f"sbe demo db not found at {path}"}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        orders = con.execute("SELECT status, COUNT(*) AS c FROM sbe_demo_orders GROUP BY status").fetchall()
        rtts = con.execute(
            """SELECT AVG(place_rtt_ms) AS avg_place, MAX(place_rtt_ms) AS max_place,
                      AVG(cancel_rtt_ms) AS avg_cancel, MAX(cancel_rtt_ms) AS max_cancel
               FROM sbe_demo_orders"""
        ).fetchone()
        fills = con.execute("SELECT COUNT(*) AS c, COALESCE(SUM(price * contracts), 0) AS notional FROM sbe_demo_fills").fetchone()
        rec = con.execute("SELECT * FROM sbe_demo_reconcile ORDER BY ts DESC LIMIT 1").fetchone()
        rec_tot = con.execute("SELECT COUNT(*) AS checks, COALESCE(SUM(drift), 0) AS total_drift FROM sbe_demo_reconcile").fetchone()
        return {
            "orders_by_status": {r["status"]: r["c"] for r in orders},
            "latency_ms": {
                "avg_place": round(rtts["avg_place"], 2) if rtts and rtts["avg_place"] is not None else None,
                "max_place": round(rtts["max_place"], 2) if rtts and rtts["max_place"] is not None else None,
                "avg_cancel": round(rtts["avg_cancel"], 2) if rtts and rtts["avg_cancel"] is not None else None,
                "max_cancel": round(rtts["max_cancel"], 2) if rtts and rtts["max_cancel"] is not None else None,
            },
            "fills": {"count": fills["c"], "notional_usd": round(fills["notional"], 2)} if fills else {},
            "reconcile_latest": dict(rec) if rec else None,
            "reconcile_totals": dict(rec_tot) if rec_tot else None,
        }
    finally:
        con.close()
