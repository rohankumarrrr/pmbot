from __future__ import annotations

import asyncio
import collections
import contextlib
import gc
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import catalog, lp
from .engines import crypto_pricer, rfq_pricer, weather_anchor
from .kalshi import sbe
from .kalshi.client import KalshiClient, KalshiError, count, dollars
from .kalshi.ws import KalshiSBEStream
from .orderbook import BookManager
from .recorder import SBERecorder
from .sbe_shield import (
    CancelAction,
    CloseAction,
    RequoteAction,
    ShieldConfig,
    ToxicFlowShield,
    TrackedQuote,
)

DEFAULT_SHADOW_DB = "data/sbe_shadow.sqlite"
DEFAULT_TAPE_DIR = "data/tape"
DEFAULT_PROD_KEY_DIR = "~/.config/pmbot/prod_readonly"
CANCEL_LATENCY_S = 0.050
LEGACY_REST_CYCLE_S = 300.0
DAY_SECONDS = 86400.0
EPS = 1e-9

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS sbe_lp_quotes (
    client_order_id TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    family TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    contracts REAL NOT NULL,
    closing INTEGER NOT NULL,
    initial_queue REAL NOT NULL,
    reward_day REAL NOT NULL,
    placed_ts REAL NOT NULL,
    closed_ts REAL,
    status TEXT NOT NULL,
    cancel_reason TEXT
);

CREATE TABLE IF NOT EXISTS sbe_lp_fills (
    id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    contracts REAL NOT NULL,
    closing INTEGER NOT NULL,
    fill_ts REAL NOT NULL,
    mid_at_fill REAL,
    is_counterfactual INTEGER NOT NULL DEFAULT 0,
    shield_reason TEXT
);

CREATE TABLE IF NOT EXISTS sbe_lp_accruals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ticker TEXT NOT NULL,
    accrued_usd REAL NOT NULL,
    delta_usd REAL NOT NULL,
    active_quotes INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sbe_rfq_signals (
    rfq_id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    market_ticker TEXT NOT NULL,
    collection_ticker TEXT NOT NULL,
    leg_count INTEGER NOT NULL,
    allowed_leg_misses INTEGER NOT NULL,
    contracts INTEGER NOT NULL,
    target_cost REAL,
    p_low REAL NOT NULL,
    p_mid REAL NOT NULL,
    p_high REAL NOT NULL,
    yes_bid REAL NOT NULL,
    no_bid REAL NOT NULL,
    should_quote INTEGER NOT NULL,
    reject_reasons TEXT NOT NULL,
    legs_json TEXT NOT NULL,
    deleted_ts REAL
);

CREATE TABLE IF NOT EXISTS sbe_crypto_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    index_id TEXT NOT NULL,
    spot REAL NOT NULL,
    strike REAL NOT NULL,
    tau_sec REAL NOT NULL,
    realized_vol REAL,
    implied_vol REAL,
    fair_prob REAL NOT NULL,
    market_bid REAL NOT NULL,
    market_ask REAL NOT NULL,
    edge REAL NOT NULL,
    side TEXT NOT NULL,
    delta_cancel_usd REAL NOT NULL,
    status TEXT NOT NULL,
    cancel_reason TEXT
);

CREATE TABLE IF NOT EXISTS sbe_crypto_fills (
    id TEXT PRIMARY KEY,
    signal_id INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    event_ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    contracts REAL NOT NULL,
    fill_ts REAL NOT NULL,
    spot_at_fill REAL,
    is_counterfactual INTEGER NOT NULL DEFAULT 0,
    cancel_reason TEXT
);

CREATE TABLE IF NOT EXISTS sbe_weather_signals (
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
    is_favorite_maker INTEGER NOT NULL,
    ladder_gap REAL
);

CREATE TABLE IF NOT EXISTS sbe_weather_ensembles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    icao TEXT NOT NULL,
    target_date TEXT NOT NULL,
    model TEXT NOT NULL,
    member_count INTEGER NOT NULL,
    mean_f REAL NOT NULL,
    std_f REAL NOT NULL,
    p10_f REAL NOT NULL,
    p50_f REAL NOT NULL,
    p90_f REAL NOT NULL,
    min_f REAL NOT NULL,
    max_f REAL NOT NULL,
    members_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sbe_rfq_outcomes (
    rfq_id TEXT PRIMARY KEY,
    market_ticker TEXT NOT NULL,
    rfq_ts REAL NOT NULL,
    deleted_ts REAL,
    checked_ts REAL NOT NULL,
    status TEXT NOT NULL,
    trade_count INTEGER NOT NULL DEFAULT 0,
    contracts REAL NOT NULL DEFAULT 0.0,
    taker_outcome_side TEXT,
    maker_price REAL,
    our_bid REAL,
    would_win INTEGER,
    gap REAL,
    winner_margin REAL,
    our_margin REAL,
    error_detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_rfq_signals_market_ts ON sbe_rfq_signals(market_ticker, ts);
CREATE INDEX IF NOT EXISTS idx_rfq_outcomes_ts ON sbe_rfq_outcomes(rfq_ts);
CREATE INDEX IF NOT EXISTS idx_rfq_outcomes_status ON sbe_rfq_outcomes(status);

CREATE TABLE IF NOT EXISTS sbe_heartbeats (
    ts REAL PRIMARY KEY,
    events_total INTEGER NOT NULL,
    events_per_sec REAL NOT NULL,
    wire_p50_ms REAL,
    wire_p95_ms REAL,
    books_tracked INTEGER NOT NULL,
    lp_active_quotes INTEGER NOT NULL,
    lp_accrued_total_usd REAL NOT NULL,
    lp_fills INTEGER NOT NULL,
    lp_counterfactual_saves INTEGER NOT NULL,
    lp_shield_cancels_json TEXT NOT NULL,
    rfqs_seen INTEGER NOT NULL,
    rfqs_independent INTEGER NOT NULL,
    rfqs_quoted INTEGER NOT NULL,
    cf_ticks INTEGER NOT NULL,
    crypto_signals INTEGER NOT NULL,
    weather_signals INTEGER NOT NULL
);
"""


@dataclass(slots=True)
class ShadowConfig:
    db_path: str = DEFAULT_SHADOW_DB
    tape_dir: str = DEFAULT_TAPE_DIR
    key_dir: str = DEFAULT_PROD_KEY_DIR
    bankroll_usd: float = 500.0
    max_quote_usd: float = 50.0
    capital_fraction: float = 0.65
    max_lp_quotes: int = 36
    min_bid_price: float = 0.15
    min_contracts: int = 10
    contracts_per_side: int = 100
    max_markets_per_family: int = 3
    lp_refresh_s: float = 300.0
    crypto_refresh_s: float = 60.0
    weather_refresh_s: float = 300.0
    ensemble_refresh_s: float = 3600.0
    heartbeat_s: float = 60.0
    max_tape_bytes: int = 2 * 1024 * 1024 * 1024
    record_tape: bool = True
    duration_s: float | None = None
    sports_leg_ttl_s: float = 15.0
    default_leg_ttl_s: float = 120.0
    leg_fetch_coalesce_s: float = 0.25
    leg_fetch_min_interval_s: float = 0.25
    rfq_outcome_delay_s: float = 5.0
    rfq_outcome_fallback_s: float = 120.0
    rfq_outcome_min_interval_s: float = 1.0
    rfq_settlement_check_s: float = 300.0
    enable_rfq_outcomes: bool = True
    shield: ShieldConfig = field(default_factory=ShieldConfig)
    rfq: rfq_pricer.RfqPricerConfig = field(
        default_factory=lambda: rfq_pricer.RfqPricerConfig(
            bankroll_usd=500.0,
            max_notional_per_rfq_usd=25.0,
            require_distinct_series=True,
        )
    )


@dataclass(slots=True)
class _ShadowOrderState:
    quote: TrackedQuote
    remaining: float
    queue_ahead: float
    cancel_effective_ts: float | None = None
    cancel_reason: str | None = None
    ghost_eligible: bool = False
    reward_day: float = 0.0


@dataclass(slots=True)
class _GhostOrderState:
    client_order_id: str
    ticker: str
    side: str
    price: float
    remaining: float
    queue_ahead: float
    expires_ts: float
    shield_reason: str
    closing: bool = False


@dataclass(slots=True)
class _CryptoShadowOrder:
    row_id: int
    ticker: str
    event_ticker: str
    index_id: str
    side: str
    price: float
    spot_at_place: float
    delta_cancel_usd: float
    placed_ts: float
    close_ts: float = float("inf")
    adverse_sign: int = 1
    contracts: float = 10.0
    remaining: float = 10.0
    queue_ahead: float = 0.0
    cancel_effective_ts: float | None = None
    cancel_reason: str | None = None
    ghost_eligible: bool = False


@dataclass(slots=True)
class _CryptoGhostOrder:
    row_id: int
    ticker: str
    event_ticker: str
    side: str
    price: float
    remaining: float
    expires_ts: float
    cancel_reason: str
    queue_ahead: float = 0.0


@dataclass(slots=True)
class _PendingRfqOutcome:
    rfq_id: str
    market_ticker: str
    ts: float
    p_mid: float
    yes_bid: float
    no_bid: float
    deleted_ts: float | None = None
    due_ts: float = 0.0
    attempts: int = 0


class ShadowStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.path, timeout=30.0, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA busy_timeout=30000;")
        self.con.executescript(SCHEMA_SQL)
        weather_cols = {row["name"] for row in self.con.execute("PRAGMA table_info(sbe_weather_signals)").fetchall()}
        if "ladder_gap" not in weather_cols:
            self.con.execute("ALTER TABLE sbe_weather_signals ADD COLUMN ladder_gap REAL")
        self.con.commit()

    def close(self) -> None:
        self.con.commit()
        self.con.close()

    def insert_lp_quote(self, q: TrackedQuote, reward_day: float) -> None:
        self.con.execute(
            """INSERT OR REPLACE INTO sbe_lp_quotes
               (client_order_id, ticker, family, side, price, contracts, closing,
                initial_queue, reward_day, placed_ts, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'resting')""",
            [
                q.client_order_id,
                q.ticker,
                q.family,
                q.side,
                q.price,
                q.contracts,
                int(q.closing),
                q.initial_queue_ahead,
                reward_day,
                q.placed_ts,
            ],
        )

    def close_lp_quote(self, cid: str, status: str, ts: float, reason: str | None = None) -> None:
        self.con.execute(
            "UPDATE sbe_lp_quotes SET status=?, closed_ts=?, cancel_reason=? WHERE client_order_id=?",
            [status, ts, reason, cid],
        )

    def insert_lp_fill(
        self,
        cid: str,
        ticker: str,
        side: str,
        price: float,
        contracts: float,
        closing: bool,
        ts: float,
        mid: float | None,
        *,
        counterfactual: bool = False,
        shield_reason: str | None = None,
    ) -> None:
        self.con.execute(
            """INSERT INTO sbe_lp_fills
               (id, client_order_id, ticker, side, price, contracts, closing, fill_ts, mid_at_fill,
                is_counterfactual, shield_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                uuid.uuid4().hex,
                cid,
                ticker,
                side,
                price,
                contracts,
                int(closing),
                ts,
                mid,
                int(counterfactual),
                shield_reason,
            ],
        )

    def insert_lp_accrual(self, ts: float, ticker: str, total_usd: float, delta_usd: float, active_quotes: int) -> None:
        self.con.execute(
            "INSERT INTO sbe_lp_accruals (ts, ticker, accrued_usd, delta_usd, active_quotes) VALUES (?, ?, ?, ?, ?)",
            [ts, ticker, total_usd, delta_usd, active_quotes],
        )

    def insert_rfq_signal(
        self,
        event: sbe.RfqCreatedEvent,
        decision: rfq_pricer.RfqQuoteDecision,
        ts: float,
        evaluated_legs: list[rfq_pricer.LegQuote] | None = None,
        snapshot_ages: list[float] | None = None,
        game_exposure: rfq_pricer.GameExposureSnapshot | None = None,
    ) -> None:
        bounds = decision.bounds
        p_low = bounds.p_low if bounds else 0.0
        p_mid = bounds.p_mid if bounds else 0.0
        p_high = bounds.p_high if bounds else 0.0
        legs_data: list[dict[str, Any]] = []
        for idx, leg in enumerate(event.legs):
            entry: dict[str, Any] = {
                "side": leg.side,
                "event": leg.event_ticker,
                "market": leg.market_ticker,
            }
            if evaluated_legs is not None and idx < len(evaluated_legs):
                lq = evaluated_legs[idx]
                age_s = (
                    snapshot_ages[idx]
                    if snapshot_ages is not None and idx < len(snapshot_ages)
                    else None
                )
                entry["category"] = lq.category
                entry["bid"] = round(lq.leg_bid, 6)
                entry["ask"] = round(lq.leg_ask, 6)
                entry["depth"] = round(lq.depth, 4)
                entry["trailing_median"] = (
                    round(lq.trailing_median_depth, 4)
                    if lq.trailing_median_depth is not None
                    else None
                )
                entry["snapshot_age_s"] = round(age_s, 3) if age_s is not None else None
                game_key = rfq_pricer.extract_sports_game_key(lq.event_ticker, lq.category)
                if game_key is not None:
                    entry["game_key"] = game_key
                    entry["game_exposure_usd"] = round(
                        game_exposure.exposure_for(game_key) if game_exposure is not None else 0.0,
                        4,
                    )
            legs_data.append(entry)
        self.con.execute(
            """INSERT OR IGNORE INTO sbe_rfq_signals
               (rfq_id, ts, market_ticker, collection_ticker, leg_count, allowed_leg_misses,
                contracts, target_cost, p_low, p_mid, p_high, yes_bid, no_bid, should_quote,
                reject_reasons, legs_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                event.rfq_id,
                ts,
                event.market_ticker,
                event.mve_collection_ticker,
                len(event.legs),
                int(event.allowed_leg_misses or 0),
                decision.contracts,
                event.target_cost,
                p_low,
                p_mid,
                p_high,
                decision.yes_bid,
                decision.no_bid,
                int(decision.should_quote),
                json.dumps(list(decision.rejection_reasons)),
                json.dumps(legs_data),
            ],
        )

    def mark_rfq_deleted(self, rfq_id: str, ts: float) -> None:
        self.con.execute(
            "UPDATE sbe_rfq_signals SET deleted_ts=? WHERE rfq_id=? AND deleted_ts IS NULL",
            [ts, rfq_id],
        )

    def has_overlapping_quoteable_rfq(
        self,
        rfq_id: str,
        market_ticker: str,
        window_start: float,
        window_end: float,
        fallback_duration_s: float = 120.0,
    ) -> bool:
        row = self.con.execute(
            """SELECT 1
               FROM sbe_rfq_signals
               WHERE should_quote = 1
                 AND market_ticker = ?
                 AND rfq_id != ?
                 AND ts <= ?
                 AND COALESCE(deleted_ts, ts + ?) >= ?
               LIMIT 1""",
            [market_ticker, rfq_id, window_end, fallback_duration_s, window_start],
        ).fetchone()
        return row is not None

    def load_recent_won_rfq_signals(self, min_ts: float) -> list[dict[str, Any]]:
        rows = self.con.execute(
            """SELECT s.rfq_id, s.ts, s.market_ticker, s.contracts, s.yes_bid, s.no_bid, s.legs_json
               FROM sbe_rfq_signals s
               JOIN sbe_rfq_outcomes o ON o.rfq_id = s.rfq_id
               WHERE s.should_quote = 1
                 AND o.status = 'traded'
                 AND o.would_win = ?
                 AND s.ts >= ?
               ORDER BY s.ts ASC""",
            [rfq_pricer.RFQ_OUTCOME_WIN, min_ts],
        ).fetchall()
        return [dict(r) for r in rows]

    def insert_rfq_outcome(
        self,
        outcome: rfq_pricer.RfqTradeOutcome,
        market_ticker: str,
        rfq_ts: float,
        deleted_ts: float | None,
        checked_ts: float,
    ) -> None:
        self.con.execute(
            """INSERT OR REPLACE INTO sbe_rfq_outcomes
               (rfq_id, market_ticker, rfq_ts, deleted_ts, checked_ts, status,
                trade_count, contracts, taker_outcome_side, maker_price, our_bid,
                would_win, gap, winner_margin, our_margin, error_detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                outcome.rfq_id,
                market_ticker,
                rfq_ts,
                deleted_ts,
                checked_ts,
                outcome.status,
                outcome.trade_count,
                outcome.contracts,
                outcome.taker_outcome_side,
                outcome.maker_price,
                outcome.our_bid,
                outcome.would_win,
                outcome.gap,
                outcome.winner_margin,
                outcome.our_margin,
                outcome.error_detail,
            ],
        )
        self.con.commit()

    def insert_crypto_signal(
        self,
        ts: float,
        ticker: str,
        event_ticker: str,
        index_id: str,
        spot: float,
        strike: float,
        tau_sec: float,
        rvol: float | None,
        iv: float | None,
        fair_prob: float,
        bid: float,
        ask: float,
        edge: float,
        side: str,
        delta_cancel_usd: float,
    ) -> int:
        cur = self.con.execute(
            """INSERT INTO sbe_crypto_signals
               (ts, ticker, event_ticker, index_id, spot, strike, tau_sec, realized_vol,
                implied_vol, fair_prob, market_bid, market_ask, edge, side, delta_cancel_usd, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'resting')""",
            [
                ts,
                ticker,
                event_ticker,
                index_id,
                spot,
                strike,
                tau_sec,
                rvol,
                iv,
                fair_prob,
                bid,
                ask,
                edge,
                side,
                delta_cancel_usd,
            ],
        )
        return int(cur.lastrowid or 0)

    def update_crypto_signal(self, row_id: int, status: str, reason: str | None = None) -> None:
        self.con.execute(
            "UPDATE sbe_crypto_signals SET status=?, cancel_reason=? WHERE id=?",
            [status, reason, row_id],
        )

    def insert_crypto_fill(
        self,
        signal_id: int,
        ticker: str,
        event_ticker: str,
        side: str,
        price: float,
        contracts: float,
        ts: float,
        spot: float | None,
        *,
        counterfactual: bool = False,
        cancel_reason: str | None = None,
    ) -> None:
        self.con.execute(
            """INSERT INTO sbe_crypto_fills
               (id, signal_id, ticker, event_ticker, side, price, contracts, fill_ts, spot_at_fill,
                is_counterfactual, cancel_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                uuid.uuid4().hex,
                signal_id,
                ticker,
                event_ticker,
                side,
                price,
                contracts,
                ts,
                spot,
                int(counterfactual),
                cancel_reason,
            ],
        )

    def insert_weather_signal(self, ts: float, sig: weather_anchor.WeatherSignal, report: weather_anchor.WeatherEventReport) -> None:
        self.con.execute(
            """INSERT INTO sbe_weather_signals
               (ts, ticker, event_ticker, icao, target_date, observed_max_f, forecast_rem_max_f,
                hard_state, fair_prob, market_bid, market_ask, edge, recommended_side,
                recommended_price, is_favorite_maker, ladder_gap)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ts,
                sig.ticker,
                sig.event_ticker,
                sig.icao,
                report.target_date.isoformat(),
                report.observed_max_f,
                report.forecast_rem_max_f,
                sig.hard_bound_state,
                sig.fair_prob,
                sig.market_bid,
                sig.market_ask,
                sig.edge_vs_mid,
                sig.favorite_side,
                sig.favorite_maker_bid,
                int(sig.favorite_side is not None),
                report.ladder_gap,
            ],
        )

    def insert_weather_ensemble(self, ens: weather_anchor.EnsembleForecast) -> None:
        self.con.execute(
            """INSERT INTO sbe_weather_ensembles
               (ts, icao, target_date, model, member_count, mean_f, std_f,
                p10_f, p50_f, p90_f, min_f, max_f, members_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ens.fetched_ts,
                ens.icao,
                ens.target_date.isoformat(),
                ens.model,
                ens.member_count,
                ens.mean_f,
                ens.std_f,
                ens.p10_f,
                ens.p50_f,
                ens.p90_f,
                ens.min_f,
                ens.max_f,
                json.dumps(list(ens.members_f)),
            ],
        )

    def insert_heartbeat(self, row: dict[str, Any]) -> None:
        self.con.execute(
            """INSERT OR REPLACE INTO sbe_heartbeats
               (ts, events_total, events_per_sec, wire_p50_ms, wire_p95_ms, books_tracked,
                lp_active_quotes, lp_accrued_total_usd, lp_fills, lp_counterfactual_saves,
                lp_shield_cancels_json, rfqs_seen, rfqs_independent, rfqs_quoted,
                cf_ticks, crypto_signals, weather_signals)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                row["ts"],
                row["events_total"],
                row["events_per_sec"],
                row["wire_p50_ms"],
                row["wire_p95_ms"],
                row["books_tracked"],
                row["lp_active_quotes"],
                row["lp_accrued_total_usd"],
                row["lp_fills"],
                row["lp_counterfactual_saves"],
                json.dumps(row["lp_shield_cancels"]),
                row["rfqs_seen"],
                row["rfqs_independent"],
                row["rfqs_quoted"],
                row["cf_ticks"],
                row["crypto_signals"],
                row["weather_signals"],
            ],
        )

    def commit(self) -> None:
        self.con.commit()


def load_prod_readonly_client(key_dir: str | Path = DEFAULT_PROD_KEY_DIR) -> KalshiClient:
    d = Path(key_dir).expanduser()
    key_id = (d / "key_id").read_text().strip()
    key_pem = (d / "private_key.pem").read_bytes()
    return KalshiClient("https://external-api.kalshi.com", key_id, key_pem, max_rps=15.0)


def prune_tape_dir(tape_dir: str | Path, max_bytes: int) -> int:
    root = Path(tape_dir)
    if not root.exists():
        return 0
    files = sorted(root.glob("*.jsonl.gz"), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    removed = 0
    while files and total > max_bytes and len(files) > 1:
        victim = files.pop(0)
        size = victim.stat().st_size
        victim.unlink(missing_ok=True)
        total -= size
        removed += 1
    return removed


def build_lp_shadow_cfg(cfg: ShadowConfig) -> Any:
    from .config import Config

    return Config(
        {
            "enabled": True,
            "capital_fraction": cfg.capital_fraction,
            "contracts_per_side": cfg.contracts_per_side,
            "min_contracts": cfg.min_contracts,
            "max_at_risk_per_quote": cfg.max_quote_usd,
            "max_quotes": cfg.max_lp_quotes,
            "min_yield_day": 0.005,
            "fill_prob_day": 0.18,
            "fill_return": [[0.15, -0.45], [0.50, -0.25], [0.85, 0.03], [1.01, 0.02]],
            "min_expected_payout": 1.0,
            "enter_after_cycles": 1,
            "offer_out_positions": True,
            "skip_held_markets": True,
            "keep_committed_while_accrued": True,
            "stay_until_payout": True,
            "exclude_categories": ["Sports"],
            "exclude_families": [],
            "min_bid_price": cfg.min_bid_price,
            "max_markets_per_family": cfg.max_markets_per_family,
            "family_prefix_len": cfg.shield.family_prefix_len,
            "exchange_indexes": [0],
            "min_hours_to_close": 24,
            "min_hours_left_in_program": 6,
            "max_day_move": 0.08,
            "max_volume_24h": 5000,
            "requote_ticks": 1,
        }
    )


def _rfq_passes_fast_independence(event: sbe.RfqCreatedEvent) -> bool:
    if event.allowed_leg_misses is None:
        return False
    if not (2 <= len(event.legs) <= 6):
        return False
    seen_markets: set[str] = set()
    seen_events: set[str] = set()
    seen_series: set[str] = set()
    seen_games: set[str] = set()
    for leg in event.legs:
        if not leg.market_ticker or not leg.event_ticker:
            return False
        if leg.market_ticker in seen_markets or leg.event_ticker in seen_events:
            return False
        series = leg.event_ticker.split("-", 1)[0]
        if series in seen_series:
            return False
        game = rfq_pricer.extract_game_key(leg.event_ticker)
        if game is not None:
            if game in seen_games:
                return False
            seen_games.add(game)
        seen_markets.add(leg.market_ticker)
        seen_events.add(leg.event_ticker)
        seen_series.add(series)
    return True


def _trade_hits_order(side: str, price: float, trade: sbe.TradeEvent) -> tuple[bool, bool]:
    if trade.is_block_trade or trade.count <= 0.0:
        return False, False
    hitting_taker = "no" if side == "yes" else "yes"
    if trade.taker_side != hitting_taker:
        return False, False
    side_trade_price = trade.yes_price if side == "yes" else round(1.0 - trade.yes_price, 6)
    through = side_trade_price < price - EPS
    at = abs(side_trade_price - price) < EPS
    return through, at


class SBEShadowEngine:
    def __init__(self, client: KalshiClient, cfg: ShadowConfig | None = None):
        self.client = client
        self.cfg = cfg or ShadowConfig()
        self.lp_cfg = build_lp_shadow_cfg(self.cfg)
        self.store = ShadowStore(self.cfg.db_path)
        self.books = BookManager()
        self.shield = ToxicFlowShield(self.cfg.shield, self.lp_cfg, in_book=False)
        self.recorder = (
            SBERecorder(
                self.cfg.tape_dir,
                prefix="prod_sbe",
                rotate_max_bytes=16 * 1024 * 1024,
                rotate_interval_s=1800.0,
            )
            if self.cfg.record_tape
            else None
        )

        self.programs: dict[str, lp.Program] = {}
        self.quotes_meta: dict[str, catalog.Quote] = {}
        self.shadow_orders: dict[str, _ShadowOrderState] = {}
        self.ghost_orders: dict[str, _GhostOrderState] = {}
        self.held_positions: dict[tuple[str, str], float] = collections.defaultdict(float)
        self._last_accrued_by_ticker: dict[str, float] = {}

        self.leg_cache: dict[str, tuple[float, rfq_pricer.LegQuote]] = {}
        self.leg_depth_history: dict[str, collections.deque[tuple[float, float]]] = {}
        self.series_categories: dict[str, str] = {}
        self._series_categories_attempted_ts: float = 0.0
        self._leg_fetch_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=2000)
        self._queued_leg_tickers: set[str] = set()
        self._recorded_rfq_ids: set[str] = set()
        self._recorded_rfq_combos: set[str] = set()
        self._pending_rfq_outcomes: dict[str, _PendingRfqOutcome] = {}
        self.game_exposure: rfq_pricer.GameExposureTracker = rfq_pricer.GameExposureTracker()
        self._last_rfq_db_ts: float = 0.0

        self.cf_buffers: dict[str, crypto_pricer.TickBuffer] = {
            "BRTI": crypto_pricer.TickBuffer("BRTI"),
            "ETHUSD_RTI": crypto_pricer.TickBuffer("ETHUSD_RTI"),
            "SOLUSD_RTI": crypto_pricer.TickBuffer("SOLUSD_RTI"),
        }
        self.crypto_orders: dict[str, _CryptoShadowOrder] = {}
        self.crypto_ghosts: dict[int, _CryptoGhostOrder] = {}
        self._subscribed_tickers: set[str] = set()
        self._subscribed_crypto_trades: set[str] = set()
        self._heartbeat_seq: int = 0
        self.crypto_fills_count: int = 0
        self.crypto_counterfactual_saves: int = 0

        self.started_ts = time.time()
        self.events_total = 0
        self.rfqs_seen = 0
        self.rfqs_independent = 0
        self.rfqs_quoted = 0
        self.rfqs_book_emptied = 0
        self.rfqs_game_capped = 0
        self.rfq_outcomes_checked = 0
        self.cf_ticks = 0
        self.crypto_signals_count = 0
        self.weather_signals_count = 0
        self.weather_ensembles_count = 0
        self._last_ensemble_ts = 0.0
        self.lp_fills_count = 0
        self.counterfactual_saves_count = 0
        self.shield_cancels: collections.Counter[str] = collections.Counter()
        self._latencies: collections.deque[float] = collections.deque(maxlen=4096)
        self._hydrate_held_game_exposure(self.started_ts)

    def _hydrate_held_game_exposure(self, now_ts: float, *, lookback_s: float = 72.0 * 3600.0) -> int:
        loaded = 0
        for row in self.store.load_recent_won_rfq_signals(now_ts - lookback_s):
            try:
                legs_raw = json.loads(row.get("legs_json") or "[]")
            except Exception:
                continue
            games: list[str] = []
            game_legs: list[tuple[str, str]] = []
            for leg in legs_raw:
                if not isinstance(leg, dict):
                    continue
                ev_t = str(leg.get("event") or "")
                cat = str(leg.get("category") or "")
                mt = str(leg.get("market") or "")
                game_key = rfq_pricer.extract_sports_game_key(ev_t, cat)
                if game_key is not None:
                    games.append(game_key)
                    if mt:
                        game_legs.append((game_key, mt))
            if not games:
                continue
            max_loss = rfq_pricer.rfq_quote_max_loss_usd(
                float(row.get("yes_bid") or 0.0),
                float(row.get("no_bid") or 0.0),
                int(row.get("contracts") or 0),
                fee_type="quadratic_with_combo_maker_fees",
                fee_multiplier=1.0,
            )
            if max_loss <= 0.0:
                continue
            self.game_exposure.record_held(
                str(row["rfq_id"]),
                str(row.get("market_ticker") or ""),
                games,
                max_loss,
                float(row.get("ts") or now_ts),
                game_leg_tickers=game_legs,
            )
            loaded += 1
        return loaded

    def _select_lp_candidates(self) -> tuple[dict[str, lp.Program], dict[str, catalog.Quote], list[lp.SideQuote]]:
        programs = lp.load_programs(self.client)
        series = {s["ticker"]: s for s in self.client.series_list()}
        self.series_categories = {
            ticker: str(info.get("category") or "")
            for ticker, info in series.items()
            if info.get("category")
        }
        self._series_categories_attempted_ts = time.time()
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
                cat = s_info.get("category") or ""
                fee_type = s_info.get("fee_type") or "quadratic"
                fee_mult = float(s_info.get("fee_multiplier") or 1.0)
                ranges = [
                    (dollars(r.get("start")), dollars(r.get("end")), dollars(r.get("step")))
                    for r in (m.get("price_ranges") or [])
                ]
                quotes[t] = catalog.Quote(
                    ticker=t,
                    event_ticker=ev_t,
                    series_ticker=st,
                    category=cat,
                    fee_type=fee_type,
                    fee_multiplier=fee_mult,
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
        eligible = [
            t
            for t, p in programs.items()
            if t in quotes and not lp.market_reasons(p, quotes[t], self.lp_cfg, now_ts)
        ]
        books = lp.fetch_books(self.client, sorted(eligible))
        ranked = lp.rank(
            programs,
            quotes,
            books,
            self.lp_cfg,
            self.cfg.bankroll_usd,
            now_ts,
            held=dict(self.held_positions),
        )
        return programs, quotes, ranked

    def place_shadow_lp_quote(
        self,
        ticker: str,
        side: str,
        price: float,
        contracts: float,
        queue_ahead: float,
        reward_day: float,
        *,
        closing: bool = False,
        now_ts: float | None = None,
    ) -> str | None:
        ts = time.time() if now_ts is None else now_ts
        if not self.shield.can_quote(ticker, price, closing=closing, now=ts):
            return None
        for st in self.shadow_orders.values():
            if st.cancel_effective_ts is None and st.quote.ticker == ticker and st.quote.side == side:
                return None
        cid = f"sbe-{uuid.uuid4().hex[:16]}"
        fam = self.shield.family_of(ticker)
        tq = TrackedQuote(
            client_order_id=cid,
            exchange_order_id=cid,
            ticker=ticker,
            family=fam,
            side=side,
            price=round(price, 4),
            contracts=float(contracts),
            initial_queue_ahead=float(queue_ahead),
            placed_ts=ts,
            closing=closing,
        )
        self.shield.register_quote(tq)
        self.shadow_orders[cid] = _ShadowOrderState(
            quote=tq,
            remaining=float(contracts),
            queue_ahead=float(queue_ahead),
            reward_day=reward_day,
        )
        self.store.insert_lp_quote(tq, reward_day)
        return cid

    def _apply_shield_actions(self, actions: list[Any], ts: float) -> None:
        for act in actions:
            if isinstance(act, CancelAction):
                self.shield_cancels[act.reason] += 1
                st = self.shadow_orders.get(act.client_order_id)
                if st is None or st.cancel_effective_ts is not None:
                    continue
                st.cancel_effective_ts = ts + CANCEL_LATENCY_S
                st.cancel_reason = act.reason
                st.ghost_eligible = act.reason in (
                    "queue_drained",
                    "sweep_detected",
                    "family_contagion",
                    "would_cross",
                )
                self.store.close_lp_quote(act.client_order_id, "cancelled", ts, act.reason)
            elif isinstance(act, RequoteAction):
                self.shield_cancels[f"requote:{act.reason}"] += 1
                st = self.shadow_orders.get(act.client_order_id)
                if st is None:
                    continue
                self.shield.remove_quote(act.client_order_id, now=ts)
                self.shadow_orders.pop(act.client_order_id, None)
                self.store.close_lp_quote(act.client_order_id, "requoted", ts, act.reason)
                book = self.books.get(act.ticker)
                prog = self.programs.get(act.ticker)
                if book and prog:
                    q_ahead = book.queue_ahead(act.side, act.new_price)
                    self.place_shadow_lp_quote(
                        act.ticker,
                        act.side,
                        act.new_price,
                        act.contracts,
                        q_ahead,
                        prog.reward_day,
                        closing=act.closing,
                        now_ts=ts,
                    )
            elif isinstance(act, CloseAction):
                book = self.books.get(act.ticker)
                prog = self.programs.get(act.ticker)
                if book is None or prog is None:
                    continue
                levels = book.yes_levels() if act.close_side == "yes" else book.no_levels()
                side_score = lp.score_side(levels, prog.target, prog.discount, 0.01)
                if side_score.ref is not None:
                    q_ahead = book.queue_ahead(act.close_side, side_score.ref)
                    self.place_shadow_lp_quote(
                        act.ticker,
                        act.close_side,
                        side_score.ref,
                        act.contracts,
                        q_ahead,
                        prog.reward_day,
                        closing=True,
                        now_ts=ts,
                    )

    def _prune_cancelled_and_ghosts(self, ts: float) -> None:
        done_orders = [
            cid
            for cid, st in self.shadow_orders.items()
            if st.cancel_effective_ts is not None and ts >= st.cancel_effective_ts
        ]
        for cid in done_orders:
            st = self.shadow_orders.pop(cid, None)
            self.shield.remove_quote(cid, now=ts)
            if st is not None and st.ghost_eligible and st.remaining > EPS and st.cancel_reason is not None:
                eff_ts = st.cancel_effective_ts if st.cancel_effective_ts is not None else ts
                self.ghost_orders[cid] = _GhostOrderState(
                    client_order_id=cid,
                    ticker=st.quote.ticker,
                    side=st.quote.side,
                    price=st.quote.price,
                    remaining=st.remaining,
                    queue_ahead=st.queue_ahead,
                    expires_ts=eff_ts + LEGACY_REST_CYCLE_S,
                    shield_reason=st.cancel_reason,
                    closing=st.quote.closing,
                )
        expired_ghosts = [cid for cid, g in self.ghost_orders.items() if ts >= g.expires_ts]
        for cid in expired_ghosts:
            self.ghost_orders.pop(cid, None)

    def _simulate_trade_on_lp(self, trade: sbe.TradeEvent, ts: float) -> list[CloseAction]:
        self._prune_cancelled_and_ghosts(ts)
        book = self.books.get(trade.market_ticker)
        mid = book.mid() if book else None
        close_actions: list[CloseAction] = []

        for cid, st in list(self.shadow_orders.items()):
            if st.quote.ticker != trade.market_ticker or st.remaining <= EPS:
                continue
            through, at = _trade_hits_order(st.quote.side, st.quote.price, trade)
            if not (through or at):
                continue
            size = trade.count
            if at:
                take = min(st.queue_ahead, size)
                st.queue_ahead -= take
                size -= take
            if not (through or (at and size > EPS)):
                continue
            qty = st.remaining if through else min(st.remaining, size)
            st.remaining -= qty
            st.quote.contracts = st.remaining
            self.lp_fills_count += 1
            self.store.insert_lp_fill(
                cid,
                st.quote.ticker,
                st.quote.side,
                st.quote.price,
                qty,
                st.quote.closing,
                ts,
                mid,
                counterfactual=False,
            )
            if st.quote.closing:
                opp = "no" if st.quote.side == "yes" else "yes"
                self.held_positions[(st.quote.ticker, opp)] = max(
                    0.0, self.held_positions[(st.quote.ticker, opp)] - qty
                )
            else:
                self.held_positions[(st.quote.ticker, st.quote.side)] += qty
                close_actions.append(
                    CloseAction(
                        ticker=st.quote.ticker,
                        close_side="no" if st.quote.side == "yes" else "yes",
                        contracts=qty,
                        source_client_order_id=cid,
                        fill_price=st.quote.price,
                    )
                )
            if st.remaining <= EPS:
                self.shield.remove_quote(cid, now=ts)
                self.shadow_orders.pop(cid, None)
                self.store.close_lp_quote(cid, "filled", ts)

        for cid, g in list(self.ghost_orders.items()):
            if g.ticker != trade.market_ticker or g.remaining <= EPS:
                continue
            through, at = _trade_hits_order(g.side, g.price, trade)
            if not (through or at):
                continue
            size = trade.count
            if at:
                take = min(g.queue_ahead, size)
                g.queue_ahead -= take
                size -= take
            if not (through or (at and size > EPS)):
                continue
            qty = g.remaining if through else min(g.remaining, size)
            g.remaining -= qty
            self.counterfactual_saves_count += 1
            self.store.insert_lp_fill(
                cid,
                g.ticker,
                g.side,
                g.price,
                qty,
                g.closing,
                ts,
                mid,
                counterfactual=True,
                shield_reason=g.shield_reason,
            )
            if g.remaining <= EPS:
                self.ghost_orders.pop(cid, None)

        return close_actions

    def handle_main_event(self, item: Any, now_ts: float | None = None) -> None:
        ts = time.time() if now_ts is None else now_ts
        self.events_total += 1
        send_ms = getattr(item, "sending_ts_ms", None)
        if isinstance(send_ms, int) and send_ms > 0:
            self._latencies.append(ts * 1000.0 - send_ms)

        if isinstance(item, sbe.OrderbookSnapshot):
            book = self.books.get(item.market_ticker)
            if book is not None:
                actions = self.shield.on_snapshot(item, book, now=ts)
                self._apply_shield_actions(actions, ts)
        elif isinstance(item, sbe.OrderbookDelta):
            if self.recorder is not None:
                self.recorder.record(item)
            book = self.books.get(item.market_ticker)
            if book is not None:
                actions = self.shield.on_delta(item, book, now=ts)
                self._apply_shield_actions(actions, ts)
        elif isinstance(item, sbe.TradeEvent):
            if self.recorder is not None:
                self.recorder.record(item)
            close_actions = self._simulate_trade_on_lp(item, ts)
            if close_actions:
                self._apply_shield_actions(close_actions, ts)
            self._simulate_trade_on_crypto(item, ts)
            book = self.books.get(item.market_ticker)
            actions = self.shield.on_trade(item, book, now=ts)
            self._apply_shield_actions(actions, ts)
        elif isinstance(item, sbe.RfqCreatedEvent):
            self.rfqs_seen += 1
            if _rfq_passes_fast_independence(item):
                self.rfqs_independent += 1
                if self.recorder is not None:
                    self.recorder.record(item)
                self._evaluate_rfq(item, ts)
        elif isinstance(item, sbe.RfqDeletedEvent):
            if item.rfq_id in self._recorded_rfq_ids:
                self.store.mark_rfq_deleted(item.rfq_id, ts)
                self._recorded_rfq_ids.discard(item.rfq_id)
            pending = self._pending_rfq_outcomes.get(item.rfq_id)
            if pending is not None:
                if pending.deleted_ts is None:
                    pending.deleted_ts = ts
                    pending.due_ts = ts + self.cfg.rfq_outcome_delay_s
            else:
                self.game_exposure.release_unfilled(item.rfq_id)

    def _leg_ttl_s(self, leg: rfq_pricer.LegQuote) -> float:
        if leg.category.strip().lower() == "sports":
            return self.cfg.sports_leg_ttl_s
        return self.cfg.default_leg_ttl_s

    def _record_leg_snapshot(self, lq: rfq_pricer.LegQuote, now_ts: float) -> rfq_pricer.LegQuote:
        window_s = self.cfg.rfq.depth_history_window_s
        hist = self.leg_depth_history.get(lq.market_ticker)
        if hist is None:
            hist = collections.deque(maxlen=64)
            self.leg_depth_history[lq.market_ticker] = hist
        while hist and now_ts - hist[0][0] > window_s:
            hist.popleft()
        prior_depths = [d for t, d in hist if t < now_ts]
        _, trailing_med = rfq_pricer.check_leg_book_emptied(
            lq.depth,
            prior_depths,
            min_ratio=self.cfg.rfq.min_depth_drop_ratio,
            min_samples=self.cfg.rfq.depth_history_min_samples,
        )
        hist.append((now_ts, lq.depth))
        enriched = rfq_pricer.LegQuote(
            market_ticker=lq.market_ticker,
            event_ticker=lq.event_ticker,
            category=lq.category,
            side=lq.side,
            yes_bid=lq.yes_bid,
            yes_ask=lq.yes_ask,
            depth=lq.depth,
            series_ticker=lq.series_ticker,
            trailing_median_depth=trailing_med,
        )
        self.leg_cache[lq.market_ticker] = (now_ts, enriched)
        return enriched

    def _evaluate_rfq(self, event: sbe.RfqCreatedEvent, ts: float) -> None:
        legs: list[rfq_pricer.LegQuote] = []
        snapshot_ages: list[float] = []
        missing: list[str] = []
        for leg in event.legs:
            cached = self.leg_cache.get(leg.market_ticker)
            if cached is None:
                missing.append(leg.market_ticker)
                continue
            cached_ts, base = cached
            age_s = max(0.0, ts - cached_ts)
            if age_s > self._leg_ttl_s(base):
                missing.append(leg.market_ticker)
                continue
            legs.append(
                rfq_pricer.LegQuote(
                    market_ticker=base.market_ticker,
                    event_ticker=leg.event_ticker or base.event_ticker,
                    category=base.category,
                    side=leg.side,
                    yes_bid=base.yes_bid,
                    yes_ask=base.yes_ask,
                    depth=base.depth,
                    series_ticker=base.series_ticker,
                    trailing_median_depth=base.trailing_median_depth,
                )
            )
            snapshot_ages.append(age_s)
        if missing:
            for mt in missing:
                if mt not in self._queued_leg_tickers and not self._leg_fetch_queue.full():
                    self._queued_leg_tickers.add(mt)
                    with contextlib.suppress(asyncio.QueueFull):
                        self._leg_fetch_queue.put_nowait(mt)
            return

        self.game_exposure.expire_stale_open(
            ts,
            self.cfg.rfq_outcome_fallback_s,
            protected_rfq_ids=set(self._pending_rfq_outcomes),
        )
        exposure_snap = self.game_exposure.snapshot()
        target_cost = event.target_cost if event.target_cost and event.target_cost > 0.0 else None
        if event.contracts and event.contracts > 0.0:
            contracts = max(1, int(event.contracts))
        else:
            contracts = 1 if target_cost is None else 0
        req = rfq_pricer.RfqRequest(
            rfq_id=event.rfq_id,
            legs=legs,
            allowed_leg_misses=event.allowed_leg_misses,
            contracts=contracts,
            target_cost_usd=target_cost,
            market_ticker=event.market_ticker,
            collection_ticker=event.mve_collection_ticker,
            created_ts=ts,
        )
        decision = rfq_pricer.generate_rfq_quote(req, self.cfg.rfq, game_exposure=exposure_snap)
        if decision.should_quote:
            self.rfqs_quoted += 1
            self.game_exposure.record_open(
                event.rfq_id,
                event.market_ticker,
                rfq_pricer.extract_request_game_keys(legs),
                decision.max_loss_usd,
                ts,
                game_leg_tickers=rfq_pricer.extract_request_game_leg_tickers(legs),
            )
        book_emptied = "leg_book_emptied" in decision.rejection_reasons
        if book_emptied:
            self.rfqs_book_emptied += 1
        game_capped = "game_exposure_cap" in decision.rejection_reasons
        if game_capped:
            self.rfqs_game_capped += 1
        should_store = (
            (event.market_ticker not in self._recorded_rfq_combos or book_emptied or game_capped)
            and (ts - self._last_rfq_db_ts >= 2.0 or len(self._recorded_rfq_combos) < 25)
        )
        if should_store:
            self.store.insert_rfq_signal(
                event,
                decision,
                ts,
                evaluated_legs=legs,
                snapshot_ages=snapshot_ages,
                game_exposure=exposure_snap,
            )
            self._recorded_rfq_ids.add(event.rfq_id)
            self._recorded_rfq_combos.add(event.market_ticker)
            if len(self._recorded_rfq_combos) > 5000:
                self._recorded_rfq_combos.clear()
            self._last_rfq_db_ts = ts
            if decision.should_quote and self.cfg.enable_rfq_outcomes:
                self._pending_rfq_outcomes[event.rfq_id] = _PendingRfqOutcome(
                    rfq_id=event.rfq_id,
                    market_ticker=event.market_ticker,
                    ts=ts,
                    p_mid=decision.bounds.p_mid if decision.bounds else 0.0,
                    yes_bid=decision.yes_bid,
                    no_bid=decision.no_bid,
                    deleted_ts=None,
                    due_ts=ts + self.cfg.rfq_outcome_fallback_s + self.cfg.rfq_outcome_delay_s,
                )
                if len(self._pending_rfq_outcomes) > 2000:
                    oldest_id = min(self._pending_rfq_outcomes, key=lambda k: self._pending_rfq_outcomes[k].due_ts)
                    self._pending_rfq_outcomes.pop(oldest_id, None)
                    self.game_exposure.release_unfilled(oldest_id)

    def _prune_crypto_cancelled_and_ghosts(self, ts: float) -> None:
        done = [
            t
            for t, o in self.crypto_orders.items()
            if o.cancel_effective_ts is not None and ts >= o.cancel_effective_ts
        ]
        for t in done:
            o = self.crypto_orders.pop(t, None)
            if o is not None and o.ghost_eligible and o.remaining > EPS and o.cancel_reason is not None:
                eff_ts = o.cancel_effective_ts if o.cancel_effective_ts is not None else ts
                self.crypto_ghosts[o.row_id] = _CryptoGhostOrder(
                    row_id=o.row_id,
                    ticker=o.ticker,
                    event_ticker=o.event_ticker,
                    side=o.side,
                    price=o.price,
                    remaining=o.remaining,
                    expires_ts=eff_ts + LEGACY_REST_CYCLE_S,
                    cancel_reason=o.cancel_reason,
                    queue_ahead=o.queue_ahead,
                )
        for t, o in list(self.crypto_orders.items()):
            if o.cancel_effective_ts is None and ts >= o.close_ts:
                self.crypto_orders.pop(t)
                self.store.update_crypto_signal(o.row_id, "expired")
        expired_g = [rid for rid, g in self.crypto_ghosts.items() if ts >= g.expires_ts]
        for rid in expired_g:
            self.crypto_ghosts.pop(rid, None)

    def _simulate_trade_on_crypto(self, trade: sbe.TradeEvent, ts: float) -> None:
        self._prune_crypto_cancelled_and_ghosts(ts)

        order = self.crypto_orders.get(trade.market_ticker)
        if order is not None and order.remaining > EPS:
            through, at = _trade_hits_order(order.side, order.price, trade)
            if through or at:
                size = trade.count
                if at:
                    take = min(order.queue_ahead, size)
                    order.queue_ahead -= take
                    size -= take
                if through or (at and size > EPS):
                    qty = order.remaining if through else min(order.remaining, size)
                    order.remaining -= qty
                    self.crypto_fills_count += 1
                    buf = self.cf_buffers.get(order.index_id)
                    spot = buf.latest().price if buf and buf.latest() else order.spot_at_place
                    self.store.insert_crypto_fill(
                        order.row_id,
                        order.ticker,
                        order.event_ticker,
                        order.side,
                        order.price,
                        qty,
                        ts,
                        spot,
                        counterfactual=False,
                    )
                    if order.remaining <= EPS:
                        self.store.update_crypto_signal(order.row_id, "filled")
                        self.crypto_orders.pop(trade.market_ticker, None)

        for rid, g in list(self.crypto_ghosts.items()):
            if g.ticker != trade.market_ticker or g.remaining <= EPS:
                continue
            through, at = _trade_hits_order(g.side, g.price, trade)
            if through or at:
                size = trade.count
                if at:
                    take = min(g.queue_ahead, size)
                    g.queue_ahead -= take
                    size -= take
                if not (through or (at and size > EPS)):
                    continue
                qty = g.remaining if through else min(g.remaining, size)
                g.remaining -= qty
                self.crypto_counterfactual_saves += 1
                self.store.insert_crypto_fill(
                    g.row_id,
                    g.ticker,
                    g.event_ticker,
                    g.side,
                    g.price,
                    qty,
                    ts,
                    None,
                    counterfactual=True,
                    cancel_reason=g.cancel_reason,
                )
                if g.remaining <= EPS:
                    self.crypto_ghosts.pop(rid, None)

    def handle_feed_event(self, item: Any, now_ts: float | None = None) -> None:
        ts = time.time() if now_ts is None else now_ts
        if not isinstance(item, sbe.CfBenchmarks5HzEvent):
            return
        self.cf_ticks += 1
        if self.recorder is not None:
            self.recorder.record(item)
        buf = self.cf_buffers.get(item.index_id)
        if buf is not None:
            buf.push(item.source_ts_ms / 1000.0, item.value_usd)
        self._prune_crypto_cancelled_and_ghosts(ts)
        for ticker, order in list(self.crypto_orders.items()):
            if order.index_id != item.index_id or order.cancel_effective_ts is not None:
                continue
            spot_move = item.value_usd - order.spot_at_place
            adverse_move = order.adverse_sign * spot_move
            if adverse_move >= order.delta_cancel_usd:
                reason = f"adverse_spot_move={spot_move:+.2f}"
                order.cancel_effective_ts = ts + CANCEL_LATENCY_S
                order.cancel_reason = reason
                order.ghost_eligible = True
                self.store.update_crypto_signal(order.row_id, "delta_cancelled", reason)

    def _prune_memory_caches(self, ts: float) -> None:
        stale_legs = [k for k, (cached_ts, _) in self.leg_cache.items() if ts - cached_ts > 300.0]
        for k in stale_legs:
            self.leg_cache.pop(k, None)
        if len(self.leg_cache) > 10000:
            oldest = sorted(self.leg_cache.items(), key=lambda kv: kv[1][0])[: len(self.leg_cache) - 8000]
            for k, _ in oldest:
                self.leg_cache.pop(k, None)
        window_s = self.cfg.rfq.depth_history_window_s
        empty_hist: list[str] = []
        for k, hist in self.leg_depth_history.items():
            while hist and ts - hist[0][0] > window_s:
                hist.popleft()
            if not hist:
                empty_hist.append(k)
        for k in empty_hist:
            self.leg_depth_history.pop(k, None)
        if len(self.leg_depth_history) > 10000:
            oldest_hist = sorted(
                self.leg_depth_history.items(),
                key=lambda kv: kv[1][-1][0] if kv[1] else 0.0,
            )[: len(self.leg_depth_history) - 8000]
            for k, _ in oldest_hist:
                self.leg_depth_history.pop(k, None)
        if len(self._recorded_rfq_ids) > 10000:
            self._recorded_rfq_ids.clear()
        stale_depth = [
            k for k, (depth_ts, _) in self.shield._recent_pre_delta_depth.items() if ts - depth_ts > 10.0
        ]
        for k in stale_depth:
            self.shield._recent_pre_delta_depth.pop(k, None)
        self._heartbeat_seq += 1
        if self._heartbeat_seq % 5 == 0:
            gc.collect()

    def flush_accruals_and_heartbeat(self, now_ts: float | None = None) -> dict[str, Any]:
        ts = time.time() if now_ts is None else now_ts
        self._prune_cancelled_and_ghosts(ts)
        self._prune_crypto_cancelled_and_ghosts(ts)
        for cid in list(self.shadow_orders):
            self.shield.accrual.flush(cid, ts)
        snaps = self.shield.accrual.snapshots_by_ticker()
        active_cnt = len(self.shadow_orders)
        for ticker, total_usd in snaps.items():
            prev = self._last_accrued_by_ticker.get(ticker, 0.0)
            delta = total_usd - prev
            if delta > 1e-6:
                self.store.insert_lp_accrual(ts, ticker, total_usd, delta, active_cnt)
                self._last_accrued_by_ticker[ticker] = total_usd

        lat = sorted(self._latencies)
        p50 = lat[len(lat) // 2] if lat else None
        p95 = lat[int(len(lat) * 0.95)] if lat else None
        elapsed = max(ts - self.started_ts, 1.0)
        hb = {
            "ts": ts,
            "events_total": self.events_total,
            "events_per_sec": round(self.events_total / elapsed, 2),
            "wire_p50_ms": round(p50, 1) if p50 is not None else None,
            "wire_p95_ms": round(p95, 1) if p95 is not None else None,
            "books_tracked": len(self.books.books),
            "lp_active_quotes": active_cnt,
            "lp_accrued_total_usd": round(self.shield.accrual.total_accrued(), 4),
            "lp_fills": self.lp_fills_count,
            "lp_counterfactual_saves": self.counterfactual_saves_count,
            "lp_shield_cancels": dict(self.shield_cancels),
            "rfqs_seen": self.rfqs_seen,
            "rfqs_independent": self.rfqs_independent,
            "rfqs_quoted": self.rfqs_quoted,
            "rfqs_game_capped": self.rfqs_game_capped,
            "rfq_game_exposure_games": len(self.game_exposure.active_games()),
            "rfq_game_exposure_max_usd": round(self.game_exposure.max_game_exposure_usd(), 4),
            "rfq_game_exposure_open": self.game_exposure.open_count,
            "rfq_game_exposure_held": self.game_exposure.held_count,
            "cf_ticks": self.cf_ticks,
            "crypto_signals": self.crypto_signals_count,
            "weather_signals": self.weather_signals_count,
        }
        self.store.insert_heartbeat(hb)
        self.store.commit()
        self._prune_memory_caches(ts)
        if self.cfg.record_tape:
            prune_tape_dir(self.cfg.tape_dir, self.cfg.max_tape_bytes)
        return hb

    def _ensure_series_categories(self) -> None:
        now = time.time()
        if self.series_categories or now - self._series_categories_attempted_ts < 60.0:
            return
        self._series_categories_attempted_ts = now
        try:
            for info in self.client.series_list():
                ticker = info.get("ticker")
                cat = info.get("category")
                if ticker and cat:
                    self.series_categories[str(ticker)] = str(cat)
        except Exception:
            pass

    async def _leg_fetcher_loop(self, stop_event: asyncio.Event) -> None:
        last_fetch_mono = 0.0
        while not stop_event.is_set():
            batch: list[str] = []
            try:
                first = await asyncio.wait_for(self._leg_fetch_queue.get(), timeout=1.0)
                batch.append(first)
            except asyncio.TimeoutError:
                continue
            deadline = time.monotonic() + max(0.0, self.cfg.leg_fetch_coalesce_s)
            while len(batch) < 50:
                try:
                    batch.append(self._leg_fetch_queue.get_nowait())
                    continue
                except asyncio.QueueEmpty:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0 or stop_event.is_set():
                        break
                    try:
                        batch.append(await asyncio.wait_for(self._leg_fetch_queue.get(), timeout=rem))
                    except asyncio.TimeoutError:
                        break
            if self.cfg.leg_fetch_min_interval_s > 0.0 and last_fetch_mono > 0.0:
                wait_s = self.cfg.leg_fetch_min_interval_s - (time.monotonic() - last_fetch_mono)
                if wait_s > 0.0:
                    await asyncio.sleep(wait_s)
            try:
                last_fetch_mono = time.monotonic()
                rows = await asyncio.to_thread(self._fetch_leg_quotes, batch)
                now_ts = time.time()
                for lq in rows:
                    self._record_leg_snapshot(lq, now_ts)
            except Exception:
                pass
            finally:
                for t in batch:
                    self._queued_leg_tickers.discard(t)

    def _fetch_leg_quotes(self, tickers: list[str]) -> list[rfq_pricer.LegQuote]:
        out: list[rfq_pricer.LegQuote] = []
        data = self.client.get("/markets", tickers=",".join(tickers), limit=len(tickers))
        markets = data.get("markets") or []
        if markets and not self.series_categories and any(not m.get("category") for m in markets):
            self._ensure_series_categories()
        for m in markets:
            yb = dollars(m.get("yes_bid_dollars"))
            ya = dollars(m.get("yes_ask_dollars"))
            if not (0.0 < yb < ya < 1.0):
                continue
            depth = max(0.0, min(count(m.get("yes_bid_size_fp")), count(m.get("yes_ask_size_fp"))))
            ev = m.get("event_ticker") or ""
            st = m.get("series_ticker") or ev.split("-", 1)[0]
            cat = m.get("category") or self.series_categories.get(st) or st
            out.append(
                rfq_pricer.LegQuote(
                    market_ticker=m["ticker"],
                    event_ticker=ev,
                    category=cat,
                    side="yes",
                    yes_bid=yb,
                    yes_ask=ya,
                    depth=depth,
                    series_ticker=st,
                )
            )
        return out

    async def _lp_refresh_loop(self, main_ws: KalshiSBEStream, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                programs, quotes, ranked = await asyncio.to_thread(self._select_lp_candidates)
                self.programs = programs
                self.quotes_meta = quotes
                for t, prog in programs.items():
                    self.shield.set_program(prog)
                picked: list[lp.SideQuote] = []
                resting = [st.quote for st in self.shadow_orders.values() if st.cancel_effective_ts is None]
                resting_sides = {(q.ticker, q.side) for q in resting}
                fam_counts: dict[str, set[str]] = collections.defaultdict(set)
                for q in resting:
                    fam_counts[self.shield.family_of(q.ticker)].add(q.ticker)
                at_risk = sum(
                    st.quote.price * st.remaining
                    for st in self.shadow_orders.values()
                    if not st.quote.closing and st.cancel_effective_ts is None
                )
                budget = self.cfg.capital_fraction * self.cfg.bankroll_usd
                for sq in ranked:
                    if len(picked) + len(self.shadow_orders) >= self.cfg.max_lp_quotes:
                        break
                    if (sq.ticker, sq.side) in resting_sides:
                        continue
                    fam = self.shield.family_of(sq.ticker)
                    family_full = sq.ticker not in fam_counts[fam] and len(fam_counts[fam]) >= self.cfg.max_markets_per_family
                    if family_full and not sq.closing:
                        continue
                    if not sq.closing and at_risk + sq.at_risk > budget:
                        continue
                    picked.append(sq)
                    fam_counts[fam].add(sq.ticker)
                    if not sq.closing:
                        at_risk += sq.at_risk

                needed_tickers = {sq.ticker for sq in picked} | {
                    st.quote.ticker for st in self.shadow_orders.values() if st.cancel_effective_ts is None
                }
                new_tickers = sorted(needed_tickers - self._subscribed_tickers)
                for _ in range(20):
                    if main_ws.connected or stop_event.is_set():
                        break
                    await asyncio.sleep(0.25)
                if new_tickers and main_ws.connected:
                    await main_ws.subscribe(["orderbook_delta", "trade"], market_tickers=new_tickers)
                    self._subscribed_tickers.update(new_tickers)

                now_ts = time.time()
                for sq in picked:
                    prog = programs.get(sq.ticker)
                    if prog is None:
                        continue
                    self.place_shadow_lp_quote(
                        sq.ticker,
                        sq.side,
                        sq.price,
                        sq.contracts,
                        sq.queue_ahead,
                        prog.reward_day,
                        closing=sq.closing,
                        now_ts=now_ts,
                    )
                self.store.commit()
            except Exception as exc:
                print(json.dumps({"sbe_shadow_err": "lp_refresh", "detail": repr(exc)}), flush=True)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.lp_refresh_s)

    async def _crypto_loop(self, main_ws: KalshiSBEStream, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                scan_ts = time.time()
                surfaces = await asyncio.to_thread(crypto_pricer.scan_live_crypto, self.client)
                now_ts = time.time()
                new_crypto_tickers: list[str] = []
                for surf in surfaces:
                    live_tick = self.cf_buffers[surf.index_id].latest() if surf.index_id in self.cf_buffers else None
                    spot = live_tick.price if live_tick is not None else surf.spot
                    rvol = surf.realized_vol
                    if rvol is None or surf.atm_implied_vol is None or (surf.atm_implied_vol - rvol) < 0.20:
                        continue
                    for opp in surf.opportunities:
                        edge = opp.edge_vs_mid
                        if abs(edge) < 0.06 or opp.ticker in self.crypto_orders:
                            continue
                        side = "yes" if edge > 0 else "no"
                        price = opp.market_bid if side == "yes" else round(1.0 - opp.market_ask, 4)
                        if price < 0.15 or price > 0.90:
                            continue
                        adverse_sign = -1 if side == "yes" else 1
                        max_fair_move = max(0.025, 0.5 * abs(edge))
                        adverse_cancel_usd = crypto_pricer.delta_cancel_threshold_usd(opp.delta, max_fair_move)
                        if live_tick is not None and adverse_sign * (spot - surf.spot) >= 0.5 * adverse_cancel_usd:
                            continue
                        row_id = self.store.insert_crypto_signal(
                            now_ts,
                            opp.ticker,
                            opp.event_ticker,
                            surf.index_id,
                            spot,
                            opp.strike,
                            surf.tau_sec,
                            rvol,
                            opp.implied_vol,
                            opp.fair_prob,
                            opp.market_bid,
                            opp.market_ask,
                            edge,
                            side,
                            adverse_cancel_usd,
                        )
                        queue_ahead = max(0.0, opp.yes_bid_size if side == "yes" else opp.yes_ask_size)
                        self.crypto_orders[opp.ticker] = _CryptoShadowOrder(
                            row_id=row_id,
                            ticker=opp.ticker,
                            event_ticker=opp.event_ticker,
                            index_id=surf.index_id,
                            side=side,
                            price=price,
                            spot_at_place=spot,
                            delta_cancel_usd=adverse_cancel_usd,
                            placed_ts=now_ts,
                            close_ts=scan_ts + surf.tau_sec,
                            adverse_sign=adverse_sign,
                            queue_ahead=queue_ahead,
                        )
                        self.crypto_signals_count += 1
                        if opp.ticker not in self._subscribed_crypto_trades:
                            new_crypto_tickers.append(opp.ticker)
                to_sub_crypto = sorted(
                    (set(new_crypto_tickers) | set(self.crypto_orders.keys())) - self._subscribed_crypto_trades
                )
                if to_sub_crypto and main_ws.connected:
                    await main_ws.subscribe(["trade"], market_tickers=to_sub_crypto)
                    self._subscribed_crypto_trades.update(to_sub_crypto)
                self.store.commit()
            except Exception as exc:
                print(json.dumps({"sbe_shadow_err": "crypto_loop", "detail": repr(exc)}), flush=True)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.crypto_refresh_s)

    async def _weather_loop(self, stop_event: asyncio.Event) -> None:
        default_stations = [
            weather_anchor.STATIONS_BY_ICAO[icao]
            for icao in sorted(
                {
                    weather_anchor.SERIES_TO_ICAO[s]
                    for s in weather_anchor.DEFAULT_LIVE_HIGH_SERIES
                    if s in weather_anchor.SERIES_TO_ICAO
                }
            )
            if icao in weather_anchor.STATIONS_BY_ICAO
        ]
        while not stop_event.is_set():
            try:
                reports = await asyncio.to_thread(weather_anchor.scan_live_weather, self.client)
                if missing := weather_anchor.missing_forecasts(reports):
                    print(json.dumps({"sbe_shadow_err": "weather_forecast_missing", "detail": missing}), flush=True)
                now_ts = time.time()
                for rep in reports:
                    if rep.remaining_hours <= 0.0:
                        continue
                    for sig in rep.signals:
                        if (
                            sig.hard_bound_state in ("dead", "locked")
                            or abs(sig.edge_vs_mid) >= 0.12
                            or sig.favorite_side is not None
                        ):
                            self.store.insert_weather_signal(now_ts, sig, rep)
                            self.weather_signals_count += 1
                self.store.commit()
            except Exception as exc:
                print(json.dumps({"sbe_shadow_err": "weather_loop", "detail": repr(exc)}), flush=True)
            if self.cfg.ensemble_refresh_s > 0 and (time.time() - self._last_ensemble_ts) >= self.cfg.ensemble_refresh_s:
                any_ok = False
                for model_name in ("ecmwf_ifs025", "ecmwf_aifs025", "gfs025", "ncep_aigefs025"):
                    try:
                        ensembles = await asyncio.to_thread(
                            weather_anchor.fetch_open_meteo_ensembles,
                            default_stations,
                            model=model_name,
                        )
                        for ens in ensembles:
                            self.store.insert_weather_ensemble(ens)
                            self.weather_ensembles_count += 1
                        self.store.commit()
                        any_ok = True
                    except Exception as exc:
                        print(
                            json.dumps({"sbe_shadow_err": f"weather_ensemble:{model_name}", "detail": repr(exc)}),
                            flush=True,
                        )
                if any_ok:
                    self._last_ensemble_ts = time.time()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.weather_refresh_s)

    def _fetch_rfq_trades(self, market_ticker: str, win_start: float, win_end: float) -> list[dict[str, Any]]:
        return list(
            self.client.trades(
                ticker=market_ticker,
                min_ts=int(win_start) - 1,
                max_ts=int(win_end) + 2,
            )
        )

    def _is_rfq_outcome_ambiguous(self, pending: _PendingRfqOutcome, win_start: float, win_end: float) -> bool:
        for other in self._pending_rfq_outcomes.values():
            if other.market_ticker != pending.market_ticker or other.rfq_id == pending.rfq_id:
                continue
            other_end = (
                other.deleted_ts
                if other.deleted_ts is not None
                else other.ts + self.cfg.rfq_outcome_fallback_s
            )
            if other.ts <= win_end and other_end >= win_start:
                return True
        return self.store.has_overlapping_quoteable_rfq(
            pending.rfq_id,
            pending.market_ticker,
            win_start,
            win_end,
            fallback_duration_s=self.cfg.rfq_outcome_fallback_s,
        )

    async def _resolve_pending_rfq_outcome(
        self,
        pending: _PendingRfqOutcome,
        now_ts: float | None = None,
    ) -> tuple[rfq_pricer.RfqTradeOutcome | None, bool]:
        ts_now = time.time() if now_ts is None else now_ts
        end_ts = (
            pending.deleted_ts
            if pending.deleted_ts is not None
            else pending.ts + self.cfg.rfq_outcome_fallback_s
        )
        win_start = pending.ts - 2.0
        win_end = end_ts + 3.0
        ambiguous = self._is_rfq_outcome_ambiguous(pending, win_start, win_end)
        if ambiguous:
            outcome = rfq_pricer.match_rfq_trades(
                rfq_id=pending.rfq_id,
                ts=pending.ts,
                deleted_ts=pending.deleted_ts,
                p_mid=pending.p_mid,
                yes_bid=pending.yes_bid,
                no_bid=pending.no_bid,
                trades=(),
                ambiguous=True,
                fallback_duration_s=self.cfg.rfq_outcome_fallback_s,
            )
            self.store.insert_rfq_outcome(outcome, pending.market_ticker, pending.ts, pending.deleted_ts, ts_now)
            self.game_exposure.release_unfilled(pending.rfq_id)
            self.rfq_outcomes_checked += 1
            return outcome, False
        try:
            trades = await asyncio.to_thread(self._fetch_rfq_trades, pending.market_ticker, win_start, win_end)
        except KalshiError as exc:
            if exc.status == 429 and pending.attempts < 3:
                return None, True
            outcome = rfq_pricer.RfqTradeOutcome(
                rfq_id=pending.rfq_id,
                status="error",
                window_start_ts=win_start,
                window_end_ts=win_end,
                error_detail=str(exc)[:300],
            )
            self.store.insert_rfq_outcome(outcome, pending.market_ticker, pending.ts, pending.deleted_ts, ts_now)
            self.game_exposure.release_unfilled(pending.rfq_id)
            self.rfq_outcomes_checked += 1
            return outcome, exc.status == 429
        except Exception as exc:
            outcome = rfq_pricer.RfqTradeOutcome(
                rfq_id=pending.rfq_id,
                status="error",
                window_start_ts=win_start,
                window_end_ts=win_end,
                error_detail=repr(exc)[:300],
            )
            self.store.insert_rfq_outcome(outcome, pending.market_ticker, pending.ts, pending.deleted_ts, ts_now)
            self.game_exposure.release_unfilled(pending.rfq_id)
            self.rfq_outcomes_checked += 1
            return outcome, False

        outcome = rfq_pricer.match_rfq_trades(
            rfq_id=pending.rfq_id,
            ts=pending.ts,
            deleted_ts=pending.deleted_ts,
            p_mid=pending.p_mid,
            yes_bid=pending.yes_bid,
            no_bid=pending.no_bid,
            trades=trades,
            ambiguous=False,
            fallback_duration_s=self.cfg.rfq_outcome_fallback_s,
        )
        self.store.insert_rfq_outcome(outcome, pending.market_ticker, pending.ts, pending.deleted_ts, ts_now)
        if outcome.status == "traded" and outcome.would_win == rfq_pricer.RFQ_OUTCOME_WIN:
            self.game_exposure.mark_held(pending.rfq_id)
        else:
            self.game_exposure.release_unfilled(pending.rfq_id)
        self.rfq_outcomes_checked += 1
        return outcome, False

    def _check_held_game_settlements_sync(self) -> int:
        tickers = sorted(self.game_exposure.held_tickers())
        if not tickers:
            return 0
        settled: set[str] = set()
        for i in range(0, len(tickers), 50):
            chunk = tickers[i : i + 50]
            try:
                data = self.client.get("/markets", tickers=",".join(chunk), limit=len(chunk))
            except Exception:
                continue
            for m in data.get("markets") or []:
                mt = str(m.get("ticker") or "")
                st = str(m.get("status") or "").strip().lower()
                res = str(m.get("result") or "").strip().lower()
                if mt and (st in ("settled", "finalized", "determined", "closed") or res in ("yes", "no")):
                    settled.add(mt)
        return self.game_exposure.release_settled_markets(settled)

    async def _rfq_settlement_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            if self.game_exposure.held_count > 0:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(self._check_held_game_settlements_sync)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.rfq_settlement_check_s)

    async def _rfq_outcome_loop(self, stop_event: asyncio.Event) -> None:
        last_call_mono = 0.0
        backoff_s = 0.0
        while not stop_event.is_set():
            if not self.cfg.enable_rfq_outcomes or not self._pending_rfq_outcomes:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=1.0)
                continue
            now_ts = time.time()
            due_items = [p for p in self._pending_rfq_outcomes.values() if p.due_ts <= now_ts]
            if not due_items:
                next_due = min(p.due_ts for p in self._pending_rfq_outcomes.values())
                wait_s = min(1.0, max(0.05, next_due - now_ts))
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                continue
            due_items.sort(key=lambda p: p.due_ts)
            pending = due_items[0]
            min_gap = max(self.cfg.rfq_outcome_min_interval_s, backoff_s)
            if min_gap > 0.0 and last_call_mono > 0.0:
                rem = min_gap - (time.monotonic() - last_call_mono)
                if rem > 0.0:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=rem)
                    if stop_event.is_set():
                        break
            last_call_mono = time.monotonic()
            pending.attempts += 1
            outcome, rate_limited = await self._resolve_pending_rfq_outcome(pending)
            if rate_limited:
                backoff_s = min(60.0, max(2.0, backoff_s * 2.0 if backoff_s > 0.0 else 2.0))
                if outcome is None:
                    pending.due_ts = time.time() + backoff_s
                else:
                    self._pending_rfq_outcomes.pop(pending.rfq_id, None)
            else:
                backoff_s = 0.0
                self._pending_rfq_outcomes.pop(pending.rfq_id, None)

    async def _heartbeat_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self.cfg.heartbeat_s)
            hb = self.flush_accruals_and_heartbeat()
            print(json.dumps({"sbe_shadow_heartbeat": hb}), flush=True)

    async def _run_main_stream(
        self,
        main_ws: KalshiSBEStream,
        stop_event: asyncio.Event,
        *,
        retry_base_s: float = 1.0,
        retry_max_s: float = 30.0,
    ) -> None:
        attempt = 0
        while not stop_event.is_set():
            try:
                async with main_ws:
                    attempt = 0
                    self._subscribed_tickers.clear()
                    self._subscribed_crypto_trades.clear()
                    await main_ws.subscribe(["communications"])
                    lp_tickers = sorted(
                        {st.quote.ticker for st in self.shadow_orders.values() if st.cancel_effective_ts is None}
                    )
                    if lp_tickers:
                        await main_ws.subscribe(["orderbook_delta", "trade"], market_tickers=lp_tickers)
                        self._subscribed_tickers.update(lp_tickers)
                    crypto_tickers = sorted(self.crypto_orders.keys())
                    if crypto_tickers:
                        await main_ws.subscribe(["trade"], market_tickers=crypto_tickers)
                        self._subscribed_crypto_trades.update(crypto_tickers)
                    async for item in main_ws:
                        self.handle_main_event(item)
                        if stop_event.is_set():
                            break
                if stop_event.is_set():
                    break
                print(json.dumps({"sbe_shadow_err": "main_ws_eof", "attempt": attempt}), flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    json.dumps({"sbe_shadow_err": "main_ws", "attempt": attempt, "detail": repr(exc)}),
                    flush=True,
                )
            delay = min(retry_max_s, retry_base_s * (2 ** min(attempt, 6)))
            attempt += 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)

    async def _run_feeds_stream(
        self,
        feeds_ws: KalshiSBEStream,
        stop_event: asyncio.Event,
        *,
        retry_base_s: float = 1.0,
        retry_max_s: float = 30.0,
    ) -> None:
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
                if stop_event.is_set():
                    break
                print(json.dumps({"sbe_shadow_err": "feeds_ws_eof", "attempt": attempt}), flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    json.dumps({"sbe_shadow_err": "feeds_ws", "attempt": attempt, "detail": repr(exc)}),
                    flush=True,
                )
            delay = min(retry_max_s, retry_base_s * (2 ** min(attempt, 6)))
            attempt += 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)

    async def run(self) -> dict[str, Any]:
        stop_event = asyncio.Event()
        main_ws = KalshiSBEStream(
            self.client,
            env="prod",
            endpoint="external-api-ws",
            book_manager=self.books,
            idle_timeout_s=90.0,
        )
        feeds_ws = KalshiSBEStream(
            self.client,
            env="prod",
            endpoint="external-feeds",
            idle_timeout_s=90.0,
        )

        async def _timer() -> None:
            if self.cfg.duration_s is not None:
                await asyncio.sleep(self.cfg.duration_s)
                stop_event.set()
                await main_ws.close()
                await feeds_ws.close()

        tasks = [
            asyncio.create_task(self._run_main_stream(main_ws, stop_event)),
            asyncio.create_task(self._run_feeds_stream(feeds_ws, stop_event)),
            asyncio.create_task(self._lp_refresh_loop(main_ws, stop_event)),
            asyncio.create_task(self._leg_fetcher_loop(stop_event)),
            asyncio.create_task(self._rfq_outcome_loop(stop_event)),
            asyncio.create_task(self._rfq_settlement_loop(stop_event)),
            asyncio.create_task(self._crypto_loop(main_ws, stop_event)),
            asyncio.create_task(self._weather_loop(stop_event)),
            asyncio.create_task(self._heartbeat_loop(stop_event)),
        ]
        if self.cfg.duration_s is not None:
            tasks.append(asyncio.create_task(_timer()))

        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for idx, res in enumerate(results):
                if isinstance(res, Exception) and not isinstance(res, asyncio.CancelledError):
                    print(
                        json.dumps({"sbe_shadow_err": "task_exit", "task_idx": idx, "detail": repr(res)}),
                        flush=True,
                    )
        finally:
            stop_event.set()
            hb = self.flush_accruals_and_heartbeat()
            if self.recorder is not None:
                self.recorder.close()
            self.store.close()
        return hb


def sbe_status(db_path: str | Path = DEFAULT_SHADOW_DB) -> dict[str, Any]:
    path = Path(db_path)
    if not path.exists():
        return {"error": f"shadow database not found at {path}"}
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        hb = con.execute("SELECT * FROM sbe_heartbeats ORDER BY ts DESC LIMIT 1").fetchone()
        first_hb = con.execute("SELECT MIN(ts) AS ts FROM sbe_heartbeats").fetchone()
        lp_quotes = con.execute("SELECT status, COUNT(*) AS c FROM sbe_lp_quotes GROUP BY status").fetchall()
        lp_fills = con.execute(
            "SELECT is_counterfactual, COUNT(*) AS c, COALESCE(SUM(price * contracts), 0) AS notional "
            "FROM sbe_lp_fills GROUP BY is_counterfactual"
        ).fetchall()
        rfq_tot = con.execute(
            "SELECT COUNT(*) AS evaluated, COALESCE(SUM(should_quote), 0) AS quoted FROM sbe_rfq_signals"
        ).fetchone()
        crypto_tot = con.execute(
            "SELECT status, COUNT(*) AS c FROM sbe_crypto_signals GROUP BY status"
        ).fetchall()
        crypto_fills = con.execute(
            "SELECT is_counterfactual, COUNT(*) AS c, COALESCE(SUM(price * contracts), 0) AS notional "
            "FROM sbe_crypto_fills GROUP BY is_counterfactual"
        ).fetchall()
        weather_tot = con.execute(
            "SELECT hard_state, COUNT(*) AS c FROM sbe_weather_signals GROUP BY hard_state"
        ).fetchall()
        acc_row = con.execute("SELECT COALESCE(SUM(delta_usd), 0.0) AS total FROM sbe_lp_accruals").fetchone()
        uptime_h = ((hb["ts"] - first_hb["ts"]) / 3600.0) if hb and first_hb and first_hb["ts"] else 0.0
        session_accrued = float(hb["lp_accrued_total_usd"]) if hb else 0.0
        all_time_accrued = max(session_accrued, float(acc_row["total"]) if acc_row else 0.0)
        pace_day = (all_time_accrued / (uptime_h / 24.0)) if uptime_h > 0.05 else 0.0
        return {
            "db_path": str(path),
            "uptime_hours": round(uptime_h, 2),
            "latest_heartbeat": dict(hb) if hb else None,
            "lp_accrued_all_time_usd": round(all_time_accrued, 4),
            "lp_accrued_session_usd": round(session_accrued, 4),
            "lp_accrued_pace_usd_day": round(pace_day, 2),
            "lp_quotes_by_status": {r["status"]: r["c"] for r in lp_quotes},
            "lp_fills_vs_counterfactual_saves": [dict(r) for r in lp_fills],
            "rfq_signals": dict(rfq_tot) if rfq_tot else {},
            "crypto_signals_by_status": {r["status"]: r["c"] for r in crypto_tot},
            "crypto_fills_vs_counterfactual_saves": [dict(r) for r in crypto_fills],
            "weather_signals_by_state": {r["hard_state"]: r["c"] for r in weather_tot},
        }
    finally:
        con.close()
