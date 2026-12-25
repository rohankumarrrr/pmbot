from __future__ import annotations

import datetime as dt
import math
import re
import statistics
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Sequence

from ..kalshi.fees import fee_per_contract, fee_rate, order_fee

Side = Literal["yes", "no"]

RFQ_OUTCOME_LOSS = 0
RFQ_OUTCOME_WIN = 1
RFQ_OUTCOME_TIE = 2

_GAME_KEY_RE = re.compile(r"^\d{2}[A-Z]{3}\d{2}(?=\d*[A-Z])[A-Z0-9]{3,}$")
_CRYPTO_HOUR_KEY_RE = re.compile(r"^(\d{2}[A-Z]{3}\d{4})(?:\d{2})?$")


@dataclass(frozen=True, slots=True)
class LegQuote:
    market_ticker: str
    event_ticker: str
    category: str
    side: Side
    yes_bid: float
    yes_ask: float
    depth: float
    series_ticker: str = ""
    trailing_median_depth: float | None = None

    def __post_init__(self) -> None:
        if self.side not in ("yes", "no"):
            raise ValueError(f"invalid side: {self.side!r}")
        if not (0.0 <= self.yes_bid <= self.yes_ask <= 1.0):
            raise ValueError(f"invalid yes bid/ask bounds: {self.yes_bid}, {self.yes_ask}")
        if self.depth < 0.0:
            raise ValueError(f"negative depth: {self.depth}")
        if self.trailing_median_depth is not None and self.trailing_median_depth < 0.0:
            raise ValueError(f"negative trailing_median_depth: {self.trailing_median_depth}")

    @property
    def effective_series_ticker(self) -> str:
        if self.series_ticker:
            return self.series_ticker
        return self.event_ticker.split("-", 1)[0]

    @property
    def leg_bid(self) -> float:
        return self.yes_bid if self.side == "yes" else 1.0 - self.yes_ask

    @property
    def leg_ask(self) -> float:
        return self.yes_ask if self.side == "yes" else 1.0 - self.yes_bid

    @property
    def leg_mid(self) -> float:
        return 0.5 * (self.leg_bid + self.leg_ask)

    @property
    def leg_spread(self) -> float:
        return self.leg_ask - self.leg_bid

    @property
    def is_two_sided(self) -> bool:
        return 0.0 < self.yes_bid < self.yes_ask < 1.0


@dataclass(frozen=True, slots=True)
class RfqRequest:
    rfq_id: str
    legs: tuple[LegQuote, ...] | list[LegQuote]
    allowed_leg_misses: int | None
    contracts: int = 1
    target_cost_usd: float | None = None
    market_ticker: str = ""
    collection_ticker: str = ""
    fee_type: str = "quadratic_with_combo_maker_fees"
    fee_multiplier: float = 1.0
    created_ts: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "legs", tuple(self.legs))
        if self.contracts < 0:
            raise ValueError(f"negative contracts: {self.contracts}")
        if self.target_cost_usd is not None and self.target_cost_usd <= 0.0:
            raise ValueError(f"non-positive target_cost_usd: {self.target_cost_usd}")


@dataclass(frozen=True, slots=True)
class RfqPricerConfig:
    bankroll_usd: float = 500.0
    kelly_fraction: float = 0.25
    max_notional_per_rfq_usd: float = 25.0
    max_bankroll_pct_per_rfq: float = 0.05
    max_bankroll_pct_per_game: float = 0.10
    correlation_haircut: float = 0.02
    edge_margin: float = 0.015
    min_leg_depth: float = 10.0
    min_depth_drop_ratio: float = 0.25
    depth_history_window_s: float = 600.0
    depth_history_min_samples: int = 3
    max_leg_spread: float = 0.15
    tick_size: float = 0.01
    max_dual_bid_price: float = 0.75
    require_distinct_categories: bool = False
    require_distinct_series: bool = True
    allow_correlated_override: bool = False


@dataclass(frozen=True, slots=True)
class CorrelationAssessment:
    accepted: bool
    correlation_risk: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FairValueBounds:
    required_wins: int
    p_low: float
    p_mid: float
    p_high: float
    effective_low: float
    effective_high: float


@dataclass(frozen=True, slots=True)
class RfqQuoteDecision:
    rfq_id: str
    should_quote: bool
    yes_bid: float
    no_bid: float
    contracts: int
    bounds: FairValueBounds | None
    correlation: CorrelationAssessment
    ev_yes_conservative: float
    ev_no_conservative: float
    ev_yes_mid: float
    ev_no_mid: float
    max_contracts_yes: int
    max_contracts_no: int
    kelly_notional_yes: float
    kelly_notional_no: float
    rejection_reasons: tuple[str, ...]
    max_loss_usd: float = 0.0
    game_exposure_before_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class GameExposureEntry:
    rfq_id: str
    market_ticker: str
    games: tuple[str, ...]
    max_loss_usd: float
    state: Literal["open", "held"]
    opened_ts: float
    game_leg_tickers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class GameExposureSnapshot:
    by_game: Mapping[str, float] = field(default_factory=dict)

    def exposure_for(self, game_key: str) -> float:
        return max(0.0, float(self.by_game.get(game_key, 0.0)))


@dataclass
class GameExposureTracker:
    entries: dict[str, GameExposureEntry] = field(default_factory=dict)
    _by_game: dict[str, float] = field(default_factory=dict)

    def _add_amount(self, games: Sequence[str], delta: float) -> None:
        for game_key in games:
            nxt = round(self._by_game.get(game_key, 0.0) + delta, 6)
            if nxt <= 1e-9:
                self._by_game.pop(game_key, None)
            else:
                self._by_game[game_key] = nxt

    def _remove_entry(self, rfq_id: str) -> GameExposureEntry | None:
        entry = self.entries.pop(rfq_id, None)
        if entry is not None:
            self._add_amount(entry.games, -entry.max_loss_usd)
        return entry

    def _record_entry(
        self,
        rfq_id: str,
        market_ticker: str,
        games: Sequence[str],
        max_loss_usd: float,
        opened_ts: float,
        state: Literal["open", "held"],
        game_leg_tickers: Sequence[tuple[str, str]] = (),
    ) -> None:
        unique_games = tuple(dict.fromkeys(g for g in games if g))
        if not unique_games or max_loss_usd <= 0.0:
            return
        if rfq_id in self.entries:
            self._remove_entry(rfq_id)
        entry = GameExposureEntry(
            rfq_id=rfq_id,
            market_ticker=market_ticker,
            games=unique_games,
            max_loss_usd=round(float(max_loss_usd), 6),
            state=state,
            opened_ts=float(opened_ts),
            game_leg_tickers=tuple(game_leg_tickers),
        )
        self.entries[rfq_id] = entry
        self._add_amount(entry.games, entry.max_loss_usd)

    def record_open(
        self,
        rfq_id: str,
        market_ticker: str,
        games: Sequence[str],
        max_loss_usd: float,
        opened_ts: float,
        *,
        game_leg_tickers: Sequence[tuple[str, str]] = (),
    ) -> None:
        self._record_entry(
            rfq_id,
            market_ticker,
            games,
            max_loss_usd,
            opened_ts,
            "open",
            game_leg_tickers,
        )

    def record_held(
        self,
        rfq_id: str,
        market_ticker: str,
        games: Sequence[str],
        max_loss_usd: float,
        opened_ts: float,
        *,
        game_leg_tickers: Sequence[tuple[str, str]] = (),
    ) -> None:
        self._record_entry(
            rfq_id,
            market_ticker,
            games,
            max_loss_usd,
            opened_ts,
            "held",
            game_leg_tickers,
        )

    def mark_held(self, rfq_id: str) -> bool:
        entry = self.entries.get(rfq_id)
        if entry is None:
            return False
        if entry.state == "held":
            return True
        self.entries[rfq_id] = GameExposureEntry(
            rfq_id=entry.rfq_id,
            market_ticker=entry.market_ticker,
            games=entry.games,
            max_loss_usd=entry.max_loss_usd,
            state="held",
            opened_ts=entry.opened_ts,
            game_leg_tickers=entry.game_leg_tickers,
        )
        return True

    def mark_held_by_market(self, market_ticker: str) -> int:
        if not market_ticker:
            return 0
        changed = 0
        for rfq_id, entry in list(self.entries.items()):
            if entry.market_ticker == market_ticker and entry.state == "open":
                self.mark_held(rfq_id)
                changed += 1
        return changed

    def release_unfilled(self, rfq_id: str) -> bool:
        entry = self.entries.get(rfq_id)
        if entry is None or entry.state != "open":
            return False
        self._remove_entry(rfq_id)
        return True

    def release_game(self, game_key: str) -> int:
        released = 0
        for rfq_id, entry in list(self.entries.items()):
            if game_key not in entry.games:
                continue
            self._add_amount((game_key,), -entry.max_loss_usd)
            remaining_games = tuple(g for g in entry.games if g != game_key)
            remaining_legs = tuple(pair for pair in entry.game_leg_tickers if pair[0] != game_key)
            if not remaining_games:
                self.entries.pop(rfq_id, None)
            else:
                self.entries[rfq_id] = GameExposureEntry(
                    rfq_id=entry.rfq_id,
                    market_ticker=entry.market_ticker,
                    games=remaining_games,
                    max_loss_usd=entry.max_loss_usd,
                    state=entry.state,
                    opened_ts=entry.opened_ts,
                    game_leg_tickers=remaining_legs,
                )
            released += 1
        return released

    def release_settled_markets(self, settled_tickers: set[str]) -> int:
        if not settled_tickers:
            return 0
        released = 0
        for rfq_id, entry in list(self.entries.items()):
            if entry.state != "held":
                continue
            if entry.market_ticker in settled_tickers:
                self._remove_entry(rfq_id)
                released += 1
                continue
            if not entry.game_leg_tickers:
                continue
            by_game: dict[str, list[str]] = {}
            for game_key, market_ticker in entry.game_leg_tickers:
                by_game.setdefault(game_key, []).append(market_ticker)
            settled_games = [
                game_key
                for game_key in entry.games
                if game_key in by_game and all(mt in settled_tickers for mt in by_game[game_key])
            ]
            if not settled_games:
                continue
            self._add_amount(settled_games, -entry.max_loss_usd)
            remaining_games = tuple(g for g in entry.games if g not in settled_games)
            remaining_legs = tuple(
                pair for pair in entry.game_leg_tickers if pair[0] not in settled_games
            )
            if not remaining_games:
                self.entries.pop(rfq_id, None)
            else:
                self.entries[rfq_id] = GameExposureEntry(
                    rfq_id=entry.rfq_id,
                    market_ticker=entry.market_ticker,
                    games=remaining_games,
                    max_loss_usd=entry.max_loss_usd,
                    state=entry.state,
                    opened_ts=entry.opened_ts,
                    game_leg_tickers=remaining_legs,
                )
            released += 1
        return released

    def expire_stale_open(
        self,
        now_ts: float,
        max_age_s: float,
        *,
        protected_rfq_ids: set[str] | None = None,
    ) -> int:
        expired = 0
        protected = protected_rfq_ids or set()
        for rfq_id, entry in list(self.entries.items()):
            if entry.state != "open" or rfq_id in protected:
                continue
            if now_ts - entry.opened_ts > max_age_s:
                self._remove_entry(rfq_id)
                expired += 1
        return expired

    def held_tickers(self) -> set[str]:
        tickers: set[str] = set()
        for entry in self.entries.values():
            if entry.state != "held":
                continue
            if entry.market_ticker:
                tickers.add(entry.market_ticker)
            for _, market_ticker in entry.game_leg_tickers:
                if market_ticker:
                    tickers.add(market_ticker)
        return tickers

    def exposure_for(self, game_key: str) -> float:
        return max(0.0, self._by_game.get(game_key, 0.0))

    def snapshot(self) -> GameExposureSnapshot:
        return GameExposureSnapshot(by_game=dict(self._by_game))

    def active_games(self) -> dict[str, float]:
        return dict(self._by_game)

    def max_game_exposure_usd(self) -> float:
        return max(self._by_game.values(), default=0.0)

    @property
    def open_count(self) -> int:
        return sum(1 for entry in self.entries.values() if entry.state == "open")

    @property
    def held_count(self) -> int:
        return sum(1 for entry in self.entries.values() if entry.state == "held")


@dataclass(frozen=True, slots=True)
class RfqTradeOutcome:
    rfq_id: str
    status: str
    trade_count: int = 0
    contracts: float = 0.0
    taker_outcome_side: str | None = None
    maker_price: float | None = None
    our_bid: float | None = None
    would_win: int | None = None
    gap: float | None = None
    winner_margin: float | None = None
    our_margin: float | None = None
    window_start_ts: float = 0.0
    window_end_ts: float = 0.0
    error_detail: str | None = None


def _parse_trade_ts(trade: Mapping[str, Any]) -> float | None:
    raw = trade.get("created_time")
    if isinstance(raw, str) and raw:
        try:
            text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            return dt.datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    for key in ("ts", "created_ts"):
        val = trade.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
    return None


def _parse_trade_volume(trade: Mapping[str, Any]) -> float:
    for key in ("count_fp", "count"):
        val = trade.get(key)
        if val not in (None, ""):
            try:
                return float(val)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _parse_trade_maker_price(trade: Mapping[str, Any], taker_side: str) -> float | None:
    other = "no" if taker_side == "yes" else "yes"
    primary_key = f"{other}_price_dollars"
    fallback_key = f"{taker_side}_price_dollars"
    raw = trade.get(primary_key)
    if raw not in (None, ""):
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None
    raw_fb = trade.get(fallback_key)
    if raw_fb not in (None, ""):
        try:
            return 1.0 - float(raw_fb)
        except (TypeError, ValueError):
            return None
    cents_key = f"{other}_price"
    raw_c = trade.get(cents_key)
    if raw_c not in (None, ""):
        try:
            val = float(raw_c)
            return val / 100.0 if val > 1.0 else val
        except (TypeError, ValueError):
            return None
    return None


def match_rfq_trades(
    rfq_id: str,
    ts: float,
    deleted_ts: float | None,
    p_mid: float,
    yes_bid: float,
    no_bid: float,
    trades: Sequence[Mapping[str, Any]],
    *,
    ambiguous: bool = False,
    pre_window_s: float = 2.0,
    post_window_s: float = 3.0,
    fallback_duration_s: float = 120.0,
    tie_tol: float = 0.001,
) -> RfqTradeOutcome:
    end_ts = deleted_ts if deleted_ts is not None else ts + fallback_duration_s
    win_start = ts - pre_window_s
    win_end = end_ts + post_window_s

    if ambiguous:
        return RfqTradeOutcome(
            rfq_id=rfq_id,
            status="ambiguous",
            window_start_ts=win_start,
            window_end_ts=win_end,
        )

    matched: list[tuple[str, float, float]] = []
    for tr in trades:
        tr_ts = _parse_trade_ts(tr)
        if tr_ts is None or tr_ts < win_start - 1e-9 or tr_ts > win_end + 1e-9:
            continue
        vol = _parse_trade_volume(tr)
        if vol <= 0.0:
            continue
        raw_side = tr.get("taker_outcome_side") or tr.get("taker_side")
        taker_side = str(raw_side or "").strip().lower()
        if taker_side not in ("yes", "no"):
            continue
        maker_p = _parse_trade_maker_price(tr, taker_side)
        if maker_p is None or not (0.0 <= maker_p <= 1.0):
            continue
        matched.append((taker_side, vol, maker_p))

    if not matched:
        return RfqTradeOutcome(
            rfq_id=rfq_id,
            status="no_trade",
            window_start_ts=win_start,
            window_end_ts=win_end,
        )

    sides = {m[0] for m in matched}
    total_vol = sum(m[1] for m in matched)
    if len(sides) > 1:
        return RfqTradeOutcome(
            rfq_id=rfq_id,
            status="ambiguous",
            trade_count=len(matched),
            contracts=round(total_vol, 6),
            window_start_ts=win_start,
            window_end_ts=win_end,
        )

    taker_side = next(iter(sides))
    maker_vwap = sum(m[1] * m[2] for m in matched) / total_vol
    if taker_side == "yes":
        our_bid = no_bid
        fair_maker = 1.0 - p_mid
    else:
        our_bid = yes_bid
        fair_maker = p_mid

    if our_bid <= 0.0:
        would_win = RFQ_OUTCOME_LOSS
        gap = None
        our_margin = None
    else:
        diff = our_bid - maker_vwap
        if abs(diff) <= tie_tol + 1e-12:
            would_win = RFQ_OUTCOME_TIE
        elif diff > tie_tol:
            would_win = RFQ_OUTCOME_WIN
        else:
            would_win = RFQ_OUTCOME_LOSS
        gap = round(maker_vwap - our_bid, 6)
        our_margin = round(fair_maker - our_bid, 6)

    winner_margin = round(fair_maker - maker_vwap, 6)
    return RfqTradeOutcome(
        rfq_id=rfq_id,
        status="traded",
        trade_count=len(matched),
        contracts=round(total_vol, 6),
        taker_outcome_side=taker_side,
        maker_price=round(maker_vwap, 6),
        our_bid=round(our_bid, 6),
        would_win=would_win,
        gap=gap,
        winner_margin=winner_margin,
        our_margin=our_margin,
        window_start_ts=win_start,
        window_end_ts=win_end,
    )


def extract_game_key(event_ticker: str) -> str | None:
    parts = event_ticker.upper().split("-")
    for part in parts[1:]:
        if _GAME_KEY_RE.match(part):
            return part
    return None


def extract_sports_game_key(event_ticker: str, category: str) -> str | None:
    if category.strip().lower() != "sports":
        return None
    parts = event_ticker.strip().upper().split("-")
    if len(parts) < 2 or not parts[1]:
        return None
    return parts[1]


def extract_request_game_keys(legs: Sequence[LegQuote]) -> tuple[str, ...]:
    keys: list[str] = []
    seen: set[str] = set()
    for leg in legs:
        key = extract_sports_game_key(leg.event_ticker, leg.category)
        if key is not None and key not in seen:
            seen.add(key)
            keys.append(key)
    return tuple(keys)


def extract_request_game_leg_tickers(legs: Sequence[LegQuote]) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for leg in legs:
        key = extract_sports_game_key(leg.event_ticker, leg.category)
        if key is not None and leg.market_ticker:
            pairs.append((key, leg.market_ticker))
    return tuple(pairs)


def rfq_quote_max_loss_usd(
    yes_bid: float,
    no_bid: float,
    contracts: int,
    *,
    fee_type: str | None = None,
    fee_multiplier: float = 1.0,
) -> float:
    if contracts <= 0:
        return 0.0
    worst_bid = max(0.0, float(yes_bid), float(no_bid))
    if worst_bid <= 0.0:
        return 0.0
    base = float(contracts) * worst_bid
    if not fee_type:
        return round(base, 6)
    return round(base + order_fee(worst_bid, contracts, True, fee_type, fee_multiplier), 6)


def extract_window_key(event_ticker: str) -> str | None:
    parts = event_ticker.upper().split("-", 1)
    if len(parts) == 2 and parts[0].endswith("15M") and parts[1]:
        return parts[1]
    return None


def extract_crypto_hour_key(event_ticker: str, category: str) -> str | None:
    if category.strip().lower() != "crypto":
        return None
    parts = event_ticker.upper().split("-")
    if len(parts) < 2:
        return None
    match = _CRYPTO_HOUR_KEY_RE.match(parts[1])
    if match is None:
        return None
    return match.group(1)


def check_leg_book_emptied(
    current_depth: float,
    prior_depths: Sequence[float],
    *,
    min_ratio: float = 0.25,
    min_samples: int = 3,
) -> tuple[bool, float | None]:
    """Check whether a leg's current top-of-book depth collapsed vs earlier snapshots.

    Requires at least ``min_samples`` earlier snapshots; returns ``(False, None)``
    when history is insufficient. Returns ``(True, trailing_median)`` when
    ``trailing_median > 0`` and ``current_depth < min_ratio * trailing_median``.
    """
    if min_samples < 1:
        raise ValueError(f"min_samples must be >= 1: {min_samples}")
    if not (0.0 <= min_ratio <= 1.0):
        raise ValueError(f"min_ratio must be in [0, 1]: {min_ratio}")
    if len(prior_depths) < min_samples:
        return False, None
    trailing_median = float(statistics.median(prior_depths))
    if trailing_median <= 0.0:
        return False, trailing_median
    return (current_depth < min_ratio * trailing_median - 1e-12), trailing_median


def check_independence(
    legs: Sequence[LegQuote],
    allowed_leg_misses: int | None,
    *,
    require_distinct_categories: bool = False,
    require_distinct_series: bool = True,
) -> CorrelationAssessment:
    reasons: list[str] = []
    correlation_risk = False

    if len(legs) < 2:
        reasons.append("too_few_legs")

    if allowed_leg_misses is None:
        reasons.append("missing_allowed_leg_misses")
    elif allowed_leg_misses < 0 or allowed_leg_misses >= len(legs):
        reasons.append("invalid_allowed_leg_misses")

    seen_markets: set[str] = set()
    seen_events: set[str] = set()
    seen_games: set[str] = set()
    seen_windows: set[str] = set()
    seen_crypto_hours: set[str] = set()
    seen_series: set[str] = set()
    seen_categories: set[str] = set()

    for leg in legs:
        if leg.market_ticker in seen_markets:
            correlation_risk = True
            if "duplicate_market_ticker" not in reasons:
                reasons.append("duplicate_market_ticker")
        seen_markets.add(leg.market_ticker)

        if leg.event_ticker in seen_events:
            correlation_risk = True
            if "duplicate_event_ticker" not in reasons:
                reasons.append("duplicate_event_ticker")
        seen_events.add(leg.event_ticker)

        game_key = extract_game_key(leg.event_ticker)
        if game_key is not None:
            if game_key in seen_games:
                correlation_risk = True
                if "same_game_correlation" not in reasons:
                    reasons.append("same_game_correlation")
            seen_games.add(game_key)

        window_key = extract_window_key(leg.event_ticker)
        if window_key is not None:
            if window_key in seen_windows:
                correlation_risk = True
                if "same_window_correlation" not in reasons:
                    reasons.append("same_window_correlation")
            seen_windows.add(window_key)

        crypto_hour_key = extract_crypto_hour_key(leg.event_ticker, leg.category)
        if crypto_hour_key is not None:
            if crypto_hour_key in seen_crypto_hours:
                correlation_risk = True
                if "same_hour_crypto_correlation" not in reasons:
                    reasons.append("same_hour_crypto_correlation")
            seen_crypto_hours.add(crypto_hour_key)

        series = leg.effective_series_ticker
        if require_distinct_series and series:
            if series in seen_series:
                correlation_risk = True
                if "duplicate_series_ticker" not in reasons:
                    reasons.append("duplicate_series_ticker")
            seen_series.add(series)

        category = leg.category.strip().lower()
        if require_distinct_categories and category:
            if category in seen_categories:
                correlation_risk = True
                if "duplicate_category" not in reasons:
                    reasons.append("duplicate_category")
            seen_categories.add(category)

    return CorrelationAssessment(
        accepted=len(reasons) == 0,
        correlation_risk=correlation_risk,
        reasons=tuple(reasons),
    )


def poisson_binomial_pmf(probabilities: Sequence[float]) -> tuple[float, ...]:
    dp = [1.0]
    for raw_p in probabilities:
        p = min(max(float(raw_p), 0.0), 1.0)
        q = 1.0 - p
        next_dp = [0.0] * (len(dp) + 1)
        for wins, prob in enumerate(dp):
            next_dp[wins] += prob * q
            next_dp[wins + 1] += prob * p
        dp = next_dp
    return tuple(dp)


def poisson_binomial_at_least(probabilities: Sequence[float], min_wins: int) -> float:
    n = len(probabilities)
    if min_wins <= 0:
        return 1.0
    if min_wins > n:
        return 0.0
    if min_wins == n:
        return math.prod(min(max(float(p), 0.0), 1.0) for p in probabilities)
    pmf = poisson_binomial_pmf(probabilities)
    return min(1.0, max(0.0, sum(pmf[min_wins:])))


def combo_win_probability(probabilities: Sequence[float], allowed_leg_misses: int) -> float:
    n = len(probabilities)
    if allowed_leg_misses < 0 or allowed_leg_misses >= n:
        raise ValueError(f"allowed_leg_misses={allowed_leg_misses} invalid for n={n}")
    return poisson_binomial_at_least(probabilities, n - allowed_leg_misses)


def compute_fair_value_bounds(
    legs: Sequence[LegQuote],
    allowed_leg_misses: int,
    correlation_haircut: float = 0.02,
) -> FairValueBounds:
    if correlation_haircut < 0.0:
        raise ValueError(f"negative correlation_haircut: {correlation_haircut}")
    required_wins = len(legs) - allowed_leg_misses
    p_low = poisson_binomial_at_least([leg.leg_bid for leg in legs], required_wins)
    p_mid = poisson_binomial_at_least([leg.leg_mid for leg in legs], required_wins)
    p_high = poisson_binomial_at_least([leg.leg_ask for leg in legs], required_wins)
    effective_low = max(0.0, p_low - correlation_haircut)
    effective_high = min(1.0, p_high + correlation_haircut)
    return FairValueBounds(
        required_wins=required_wins,
        p_low=p_low,
        p_mid=p_mid,
        p_high=p_high,
        effective_low=effective_low,
        effective_high=effective_high,
    )


def _floor_tick(price: float, tick_size: float) -> float:
    if price < tick_size - 1e-12:
        return 0.0
    ticks = math.floor(price / tick_size + 1e-9)
    floored = round(ticks * tick_size, 6)
    max_price = round(1.0 - tick_size, 6)
    return min(max(floored, 0.0), max_price)


def _is_valid_tick(price: float, tick_size: float) -> bool:
    if price == 0.0:
        return True
    scaled = price / tick_size
    return abs(scaled - round(scaled)) < 1e-7


def validate_rfq_quote(
    yes_bid: float,
    no_bid: float,
    tick_size: float = 0.01,
    max_dual_bid_price: float = 0.75,
) -> tuple[bool, tuple[str, ...]]:
    reasons: list[str] = []
    if yes_bid < 0.0 or no_bid < 0.0:
        reasons.append("negative_bid")
    if yes_bid >= 1.0 or no_bid >= 1.0:
        reasons.append("bid_at_or_above_one")
    if yes_bid == 0.0 and no_bid == 0.0:
        reasons.append("both_bids_zero")
    if not _is_valid_tick(yes_bid, tick_size) or not _is_valid_tick(no_bid, tick_size):
        reasons.append("invalid_tick_increment")
    if yes_bid + no_bid >= 1.0 - 1e-9:
        reasons.append("sum_ge_one")
    if yes_bid > max_dual_bid_price + 1e-9 and no_bid > max_dual_bid_price + 1e-9:
        reasons.append("dual_bid_exceeds_cap")
    return (len(reasons) == 0, tuple(reasons))


def max_profitable_bid(
    conservative_prob: float,
    edge_margin: float,
    maker_fee_rate: float,
    tick_size: float = 0.01,
) -> float:
    target = conservative_prob - edge_margin
    if target < tick_size:
        return 0.0
    if maker_fee_rate <= 0.0:
        raw = target
    else:
        b_linear = 1.0 + maker_fee_rate
        discriminant = b_linear * b_linear - 4.0 * maker_fee_rate * target
        if discriminant < 0.0:
            return 0.0
        raw = (b_linear - math.sqrt(discriminant)) / (2.0 * maker_fee_rate)
    bid = _floor_tick(raw, tick_size)
    while bid >= tick_size - 1e-12:
        fee = maker_fee_rate * bid * (1.0 - bid)
        if conservative_prob - bid - fee >= edge_margin - 1e-12:
            return bid
        bid = _floor_tick(bid - tick_size, tick_size)
    return 0.0


def binary_kelly_fraction(win_prob: float, effective_cost: float) -> float:
    if not (0.0 < effective_cost < 1.0):
        return 0.0
    if win_prob <= effective_cost:
        return 0.0
    return min(1.0, (win_prob - effective_cost) / (1.0 - effective_cost))


def _resolve_requested_contracts(request: RfqRequest, bid_price: float) -> int:
    if request.contracts > 0:
        return request.contracts
    if request.target_cost_usd is not None and bid_price > 0.0:
        return max(1, math.floor(request.target_cost_usd / bid_price))
    return 1


def generate_rfq_quote(
    request: RfqRequest,
    config: RfqPricerConfig | None = None,
    game_exposure: GameExposureSnapshot | None = None,
) -> RfqQuoteDecision:
    cfg = config or RfqPricerConfig()
    correlation = check_independence(
        request.legs,
        request.allowed_leg_misses,
        require_distinct_categories=cfg.require_distinct_categories,
        require_distinct_series=cfg.require_distinct_series,
    )

    structural_blocks = tuple(
        r for r in correlation.reasons
        if r in ("too_few_legs", "missing_allowed_leg_misses", "invalid_allowed_leg_misses")
    )
    if structural_blocks or (correlation.correlation_risk and not cfg.allow_correlated_override):
        return RfqQuoteDecision(
            rfq_id=request.rfq_id,
            should_quote=False,
            yes_bid=0.0,
            no_bid=0.0,
            contracts=request.contracts,
            bounds=None,
            correlation=correlation,
            ev_yes_conservative=0.0,
            ev_no_conservative=0.0,
            ev_yes_mid=0.0,
            ev_no_mid=0.0,
            max_contracts_yes=0,
            max_contracts_no=0,
            kelly_notional_yes=0.0,
            kelly_notional_no=0.0,
            rejection_reasons=correlation.reasons,
        )

    assert request.allowed_leg_misses is not None
    quality_reasons: list[str] = []
    min_depth = min(leg.depth for leg in request.legs)
    if min_depth < cfg.min_leg_depth:
        quality_reasons.append("insufficient_leg_depth")
    if any(
        leg.trailing_median_depth is not None
        and leg.trailing_median_depth > 0.0
        and leg.depth < cfg.min_depth_drop_ratio * leg.trailing_median_depth - 1e-12
        for leg in request.legs
    ):
        quality_reasons.append("leg_book_emptied")
    if any(leg.leg_spread > cfg.max_leg_spread + 1e-12 for leg in request.legs):
        quality_reasons.append("wide_leg_spread")

    bounds = compute_fair_value_bounds(
        request.legs,
        request.allowed_leg_misses,
        correlation_haircut=cfg.correlation_haircut,
    )

    if quality_reasons:
        return RfqQuoteDecision(
            rfq_id=request.rfq_id,
            should_quote=False,
            yes_bid=0.0,
            no_bid=0.0,
            contracts=request.contracts,
            bounds=bounds,
            correlation=correlation,
            ev_yes_conservative=0.0,
            ev_no_conservative=0.0,
            ev_yes_mid=0.0,
            ev_no_mid=0.0,
            max_contracts_yes=0,
            max_contracts_no=0,
            kelly_notional_yes=0.0,
            kelly_notional_no=0.0,
            rejection_reasons=tuple(quality_reasons),
        )

    maker_rate = fee_rate(True, request.fee_type, request.fee_multiplier)
    yes_bid = max_profitable_bid(bounds.effective_low, cfg.edge_margin, maker_rate, cfg.tick_size)
    no_bid = max_profitable_bid(1.0 - bounds.effective_high, cfg.edge_margin, maker_rate, cfg.tick_size)

    while yes_bid > 0.0 and no_bid > 0.0 and (
        yes_bid + no_bid >= 1.0 - 1e-9
        or (yes_bid > cfg.max_dual_bid_price + 1e-9 and no_bid > cfg.max_dual_bid_price + 1e-9)
    ):
        if yes_bid >= no_bid:
            yes_bid = _floor_tick(yes_bid - cfg.tick_size, cfg.tick_size)
        else:
            no_bid = _floor_tick(no_bid - cfg.tick_size, cfg.tick_size)

    notional_cap = min(cfg.max_notional_per_rfq_usd, cfg.bankroll_usd * cfg.max_bankroll_pct_per_rfq)

    def side_metrics(bid: float, p_cons: float, p_mid_side: float) -> tuple[float, float, float, int]:
        if bid <= 0.0:
            return 0.0, 0.0, 0.0, 0
        unit_fee = fee_per_contract(bid, True, request.fee_type, request.fee_multiplier)
        eff_cost = bid + unit_fee
        ev_cons = p_cons - eff_cost
        ev_mid_val = p_mid_side - eff_cost
        if ev_cons <= 0.0 or ev_mid_val <= 0.0:
            return ev_cons, ev_mid_val, 0.0, 0
        k_full = binary_kelly_fraction(p_cons, eff_cost)
        kelly_usd = min(cfg.kelly_fraction * k_full * cfg.bankroll_usd, notional_cap)
        max_qty = min(math.floor(kelly_usd / eff_cost), math.floor(min_depth)) if eff_cost > 0.0 else 0
        return ev_cons, ev_mid_val, kelly_usd, max(0, max_qty)

    ev_yes_cons, ev_yes_mid, kelly_yes_usd, max_qty_yes = side_metrics(
        yes_bid, bounds.effective_low, bounds.p_mid
    )
    ev_no_cons, ev_no_mid, kelly_no_usd, max_qty_no = side_metrics(
        no_bid, 1.0 - bounds.effective_high, 1.0 - bounds.p_mid
    )

    req_qty_yes = _resolve_requested_contracts(request, yes_bid) if yes_bid > 0.0 else 0
    req_qty_no = _resolve_requested_contracts(request, no_bid) if no_bid > 0.0 else 0

    final_yes_bid = yes_bid if (yes_bid > 0.0 and req_qty_yes <= max_qty_yes and ev_yes_cons > 0.0) else 0.0
    final_no_bid = no_bid if (no_bid > 0.0 and req_qty_no <= max_qty_no and ev_no_cons > 0.0) else 0.0

    valid, val_reasons = validate_rfq_quote(
        final_yes_bid, final_no_bid, tick_size=cfg.tick_size, max_dual_bid_price=cfg.max_dual_bid_price
    )
    rejection_reasons: list[str] = []
    if not valid:
        if yes_bid == 0.0 and no_bid == 0.0:
            rejection_reasons.append("no_positive_ev_bid")
        elif (yes_bid > 0.0 and final_yes_bid == 0.0) or (no_bid > 0.0 and final_no_bid == 0.0):
            rejection_reasons.append("exceeds_risk_or_kelly_cap")
        else:
            rejection_reasons.extend(val_reasons)

    quoted_contracts = max(
        req_qty_yes if final_yes_bid > 0.0 else 0,
        req_qty_no if final_no_bid > 0.0 else 0,
    )

    game_keys = extract_request_game_keys(request.legs)
    prior_game_exposure = (
        max((game_exposure.exposure_for(g) for g in game_keys), default=0.0)
        if (game_exposure is not None and game_keys)
        else 0.0
    )
    max_loss_usd = 0.0
    if valid:
        max_loss_usd = rfq_quote_max_loss_usd(
            final_yes_bid,
            final_no_bid,
            quoted_contracts,
            fee_type=request.fee_type,
            fee_multiplier=request.fee_multiplier,
        )
        game_cap_usd = cfg.bankroll_usd * cfg.max_bankroll_pct_per_game
        if game_keys and any(
            ((game_exposure.exposure_for(g) if game_exposure is not None else 0.0) + max_loss_usd)
            > game_cap_usd + 1e-12
            for g in game_keys
        ):
            valid = False
            final_yes_bid = 0.0
            final_no_bid = 0.0
            max_loss_usd = 0.0
            rejection_reasons.append("game_exposure_cap")

    return RfqQuoteDecision(
        rfq_id=request.rfq_id,
        should_quote=valid,
        yes_bid=final_yes_bid,
        no_bid=final_no_bid,
        contracts=quoted_contracts if valid else request.contracts,
        bounds=bounds,
        correlation=correlation,
        ev_yes_conservative=ev_yes_cons if final_yes_bid > 0.0 else 0.0,
        ev_no_conservative=ev_no_cons if final_no_bid > 0.0 else 0.0,
        ev_yes_mid=ev_yes_mid if final_yes_bid > 0.0 else 0.0,
        ev_no_mid=ev_no_mid if final_no_bid > 0.0 else 0.0,
        max_contracts_yes=max_qty_yes,
        max_contracts_no=max_qty_no,
        kelly_notional_yes=kelly_yes_usd,
        kelly_notional_no=kelly_no_usd,
        rejection_reasons=tuple(rejection_reasons),
        max_loss_usd=max_loss_usd,
        game_exposure_before_usd=round(prior_game_exposure, 6),
    )


@dataclass(frozen=True, slots=True)
class RfqCreatedEvent:
    rfq_id: str
    leg_tickers: tuple[tuple[str, Side], ...]
    allowed_leg_misses: int | None
    contracts: int = 1
    target_cost_usd: float | None = None
    market_ticker: str = ""
    collection_ticker: str = ""
    fee_type: str = "quadratic_with_combo_maker_fees"
    fee_multiplier: float = 1.0
    ts: float = 0.0


@dataclass(frozen=True, slots=True)
class RfqDeletedEvent:
    rfq_id: str
    reason: str = "deleted"
    ts: float = 0.0


@dataclass(frozen=True, slots=True)
class RfqAcceptedEvent:
    rfq_id: str
    maker_side: Side
    fill_price: float
    contracts: int
    ts: float = 0.0


@dataclass(frozen=True, slots=True)
class RfqSettlementEvent:
    rfq_id: str
    combo_won: bool
    ts: float = 0.0


@dataclass(slots=True)
class ShadowRfqRecord:
    rfq_id: str
    created_ts: float
    decision: RfqQuoteDecision
    fee_type: str
    fee_multiplier: float
    status: str = "open"
    deleted_ts: float | None = None
    delete_reason: str | None = None
    filled_side: Side | None = None
    fill_price: float | None = None
    filled_contracts: int = 0
    expected_ev_usd: float = 0.0
    realized_pnl_usd: float | None = None


@dataclass(frozen=True, slots=True)
class ShadowReplaySummary:
    rfqs_seen: int
    rfqs_quoted: int
    rfqs_rejected: int
    rfqs_deleted: int
    fills_simulated: int
    settled_fills: int
    expected_ev_usd: float
    realized_pnl_usd: float
    max_drawdown_usd: float
    rejection_counts: dict[str, int]


@dataclass
class RfqShadowTracker:
    config: RfqPricerConfig = field(default_factory=RfqPricerConfig)
    records: dict[str, ShadowRfqRecord] = field(default_factory=dict)
    _equity_curve: list[float] = field(default_factory=lambda: [0.0])

    def on_rfq_created(
        self,
        event: RfqCreatedEvent,
        leg_books: Mapping[str, LegQuote],
    ) -> RfqQuoteDecision:
        legs: list[LegQuote] = []
        missing: list[str] = []
        for market_ticker, side in event.leg_tickers:
            book = leg_books.get(market_ticker)
            if book is None:
                missing.append(market_ticker)
                continue
            legs.append(
                LegQuote(
                    market_ticker=book.market_ticker,
                    event_ticker=book.event_ticker,
                    category=book.category,
                    side=side,
                    yes_bid=book.yes_bid,
                    yes_ask=book.yes_ask,
                    depth=book.depth,
                    series_ticker=book.series_ticker,
                    trailing_median_depth=book.trailing_median_depth,
                )
            )

        if missing:
            corr = CorrelationAssessment(False, False, ("missing_leg_orderbook",))
            decision = RfqQuoteDecision(
                rfq_id=event.rfq_id,
                should_quote=False,
                yes_bid=0.0,
                no_bid=0.0,
                contracts=event.contracts,
                bounds=None,
                correlation=corr,
                ev_yes_conservative=0.0,
                ev_no_conservative=0.0,
                ev_yes_mid=0.0,
                ev_no_mid=0.0,
                max_contracts_yes=0,
                max_contracts_no=0,
                kelly_notional_yes=0.0,
                kelly_notional_no=0.0,
                rejection_reasons=("missing_leg_orderbook",),
            )
        else:
            req = RfqRequest(
                rfq_id=event.rfq_id,
                legs=legs,
                allowed_leg_misses=event.allowed_leg_misses,
                contracts=event.contracts,
                target_cost_usd=event.target_cost_usd,
                market_ticker=event.market_ticker,
                collection_ticker=event.collection_ticker,
                fee_type=event.fee_type,
                fee_multiplier=event.fee_multiplier,
                created_ts=event.ts,
            )
            decision = generate_rfq_quote(req, self.config)

        self.records[event.rfq_id] = ShadowRfqRecord(
            rfq_id=event.rfq_id,
            created_ts=event.ts,
            decision=decision,
            fee_type=event.fee_type,
            fee_multiplier=event.fee_multiplier,
            status="quoted" if decision.should_quote else "rejected",
        )
        return decision

    def on_rfq_deleted(self, event: RfqDeletedEvent) -> None:
        rec = self.records.get(event.rfq_id)
        if rec is None:
            return
        rec.deleted_ts = event.ts
        rec.delete_reason = event.reason
        if rec.status == "quoted":
            rec.status = "deleted"

    def on_rfq_accepted(self, event: RfqAcceptedEvent) -> bool:
        rec = self.records.get(event.rfq_id)
        if rec is None or not rec.decision.should_quote or rec.status != "quoted":
            return False
        our_bid = rec.decision.yes_bid if event.maker_side == "yes" else rec.decision.no_bid
        if our_bid <= 0.0 or event.fill_price > our_bid + 1e-9:
            return False
        max_qty = (
            rec.decision.max_contracts_yes
            if event.maker_side == "yes"
            else rec.decision.max_contracts_no
        )
        if event.contracts <= 0 or event.contracts > max_qty:
            return False

        ev_unit = (
            rec.decision.ev_yes_mid
            if event.maker_side == "yes"
            else rec.decision.ev_no_mid
        )
        rec.status = "filled"
        rec.filled_side = event.maker_side
        rec.fill_price = our_bid
        rec.filled_contracts = event.contracts
        rec.expected_ev_usd = ev_unit * event.contracts
        return True

    def on_settlement(self, event: RfqSettlementEvent) -> float:
        rec = self.records.get(event.rfq_id)
        if rec is None or rec.status != "filled" or rec.filled_side is None or rec.fill_price is None:
            return 0.0
        won = event.combo_won if rec.filled_side == "yes" else (not event.combo_won)
        payout = float(rec.filled_contracts) if won else 0.0
        cost = rec.fill_price * rec.filled_contracts
        fee = order_fee(
            rec.fill_price,
            rec.filled_contracts,
            True,
            rec.fee_type,
            rec.fee_multiplier,
        )
        pnl = payout - cost - fee
        rec.realized_pnl_usd = pnl
        rec.status = "settled"
        self._equity_curve.append(self._equity_curve[-1] + pnl)
        return pnl

    def summary(self) -> ShadowReplaySummary:
        rejection_counts: dict[str, int] = {}
        quoted = 0
        rejected = 0
        deleted = 0
        fills = 0
        settled = 0
        expected_ev = 0.0
        realized = 0.0

        for rec in self.records.values():
            if rec.decision.should_quote:
                quoted += 1
            else:
                rejected += 1
                for reason in rec.decision.rejection_reasons:
                    rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
            if rec.status == "deleted":
                deleted += 1
            if rec.filled_side is not None:
                fills += 1
                expected_ev += rec.expected_ev_usd
            if rec.realized_pnl_usd is not None:
                settled += 1
                realized += rec.realized_pnl_usd

        peak = self._equity_curve[0]
        max_dd = 0.0
        for equity in self._equity_curve:
            if equity > peak:
                peak = equity
            dd = peak - equity
            if dd > max_dd:
                max_dd = dd

        return ShadowReplaySummary(
            rfqs_seen=len(self.records),
            rfqs_quoted=quoted,
            rfqs_rejected=rejected,
            rfqs_deleted=deleted,
            fills_simulated=fills,
            settled_fills=settled,
            expected_ev_usd=expected_ev,
            realized_pnl_usd=realized,
            max_drawdown_usd=max_dd,
            rejection_counts=rejection_counts,
        )
