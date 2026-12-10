from __future__ import annotations

import datetime as dt
import math
import statistics
from collections import deque
from dataclasses import dataclass, field
from typing import Literal, Sequence

import httpx
from scipy.optimize import brentq
from scipy.stats import t as student_t

from ..kalshi.client import KalshiClient, count, dollars
from ..kalshi.fees import fee_rate
from ..lp import Program, load_programs

YEAR_SEC = 365.0 * 86400.0

IndexId = Literal["BRTI", "ETHUSD_RTI", "SOLUSD_RTI"]
AssetSymbol = Literal["BTC", "ETH", "SOL"]

SERIES_TO_INDEX: dict[str, IndexId] = {
    "KXBTCD": "BRTI",
    "KXBTC": "BRTI",
    "KXBTC15M": "BRTI",
    "KXBTCMAXMON": "BRTI",
    "KXBTCMINMON": "BRTI",
    "KXBTCEVENT": "BRTI",
    "KXETHD": "ETHUSD_RTI",
    "KXETH": "ETHUSD_RTI",
    "KXETH15M": "ETHUSD_RTI",
    "KXETHMAXMON": "ETHUSD_RTI",
    "KXETHMINMON": "ETHUSD_RTI",
    "KXETHEVENT": "ETHUSD_RTI",
    "KXSOLD": "SOLUSD_RTI",
    "KXSOL": "SOLUSD_RTI",
    "KXSOL15M": "SOLUSD_RTI",
    "KXSOLMAXMON": "SOLUSD_RTI",
    "KXSOLMINMON": "SOLUSD_RTI",
    "KXSOLEVENT": "SOLUSD_RTI",
}

INDEX_TO_ASSET: dict[IndexId, AssetSymbol] = {
    "BRTI": "BTC",
    "ETHUSD_RTI": "ETH",
    "SOLUSD_RTI": "SOL",
}


def norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _dist_cdf(z: float, df: float | None) -> float:
    if df is None:
        return norm_cdf(z)
    if df <= 2.0:
        raise ValueError(f"student-t df must exceed 2.0, got {df}")
    scale = math.sqrt((df - 2.0) / df)
    return float(student_t.cdf(z / scale, df=df))


def _dist_pdf(z: float, df: float | None) -> float:
    if df is None:
        return norm_pdf(z)
    if df <= 2.0:
        raise ValueError(f"student-t df must exceed 2.0, got {df}")
    scale = math.sqrt((df - 2.0) / df)
    return float(student_t.pdf(z / scale, df=df)) / scale


@dataclass(frozen=True, slots=True)
class Tick:
    ts: float
    price: float
    index_id: IndexId = "BRTI"

    def __post_init__(self) -> None:
        if self.price <= 0.0:
            raise ValueError(f"non-positive tick price: {self.price}")


@dataclass
class TickBuffer:
    index_id: IndexId = "BRTI"
    window_sec: float = 3600.0
    _ticks: deque[Tick] = field(default_factory=deque)

    def push(self, ts: float, price: float) -> None:
        self._ticks.append(Tick(ts=ts, price=price, index_id=self.index_id))
        cutoff = ts - self.window_sec
        while self._ticks and self._ticks[0].ts < cutoff:
            self._ticks.popleft()

    def extend(self, ticks: Sequence[Tick]) -> None:
        for tick in sorted(ticks, key=lambda item: item.ts):
            self.push(tick.ts, tick.price)

    def latest(self) -> Tick | None:
        return self._ticks[-1] if self._ticks else None

    def samples_in_window(self, start_ts: float, end_ts: float) -> list[Tick]:
        return [tick for tick in self._ticks if start_ts <= tick.ts <= end_ts]

    def realized_vol_annualized(
        self,
        lookback_sec: float = 900.0,
        sample_interval_sec: float = 1.0,
        min_returns: int = 10,
    ) -> float | None:
        if not self._ticks:
            return None
        end_ts = self._ticks[-1].ts
        start_ts = end_ts - lookback_sec
        window = [tick for tick in self._ticks if tick.ts >= start_ts]
        if len(window) < min_returns + 1:
            return None

        sampled: list[Tick] = [window[0]]
        for tick in window[1:]:
            if sample_interval_sec <= 0.0 or (tick.ts - sampled[-1].ts) >= sample_interval_sec - 1e-9:
                sampled.append(tick)

        if len(sampled) < min_returns + 1:
            return None

        elapsed = sampled[-1].ts - sampled[0].ts
        if elapsed <= 0.0:
            return None

        sum_sq = 0.0
        for prev, curr in zip(sampled, sampled[1:]):
            r = math.log(curr.price / prev.price)
            sum_sq += r * r
        return math.sqrt((sum_sq / elapsed) * YEAR_SEC)

    def jump_stats(
        self,
        *,
        short_sec: float = 30.0,
        long_sec: float = 900.0,
        sample_interval_sec: float = 1.0,
        min_short_returns: int = 5,
        min_long_returns: int = 20,
    ) -> "JumpStats | None":
        """Compute short/long realized-vol spike ratio and bipower-variation jump share.

        Uses Barndorff-Nielsen & Shephard bipower variation BV = (pi/2) * sum(|r_i| * |r_{i-1}|)
        on 1-second sampled 5 Hz CF Benchmarks ticks to isolate discontinuous jump bursts
        from continuous diffusive volatility.
        """
        if not self._ticks:
            return None
        rv_long = self.realized_vol_annualized(
            lookback_sec=long_sec,
            sample_interval_sec=sample_interval_sec,
            min_returns=min_long_returns,
        )
        rv_short = self.realized_vol_annualized(
            lookback_sec=short_sec,
            sample_interval_sec=sample_interval_sec,
            min_returns=min_short_returns,
        )
        end_ts = self._ticks[-1].ts
        window = [t for t in self._ticks if t.ts >= end_ts - short_sec]
        if len(window) < min_short_returns + 1:
            return None
        sampled: list[Tick] = [window[0]]
        for tick in window[1:]:
            if sample_interval_sec <= 0.0 or (tick.ts - sampled[-1].ts) >= sample_interval_sec - 1e-9:
                sampled.append(tick)
        if len(sampled) < min_short_returns + 1:
            return None
        stats = bipower_jump_stats([t.price for t in sampled])
        if stats is None:
            return None
        jump_share, max_abs_ret = stats
        rv_ratio = (rv_short / rv_long) if (rv_short is not None and rv_long is not None and rv_long > 1e-9) else None
        return JumpStats(
            rv_short=rv_short,
            rv_long=rv_long,
            rv_ratio=rv_ratio,
            jump_share=jump_share,
            max_abs_log_ret=max_abs_ret,
            returns_count=len(sampled) - 1,
        )


@dataclass(frozen=True, slots=True)
class JumpStats:
    rv_short: float | None
    rv_long: float | None
    rv_ratio: float | None
    jump_share: float
    max_abs_log_ret: float
    returns_count: int


def bipower_jump_stats(prices: Sequence[float]) -> tuple[float, float] | None:
    """Return (bipower_jump_share in [0, 1], max_abs_log_return) for a price series."""
    rets: list[float] = []
    for prev, curr in zip(prices, prices[1:]):
        if prev > 0.0 and curr > 0.0:
            rets.append(math.log(curr / prev))
    if len(rets) < 2:
        return None
    rv = sum(r * r for r in rets)
    max_abs = max(abs(r) for r in rets)
    if rv <= 1e-18:
        return 0.0, max_abs
    # Finite-sample unbiased scaling factor n / (n - 1) for BV
    n = len(rets)
    bv = (math.pi / 2.0) * (n / (n - 1)) * sum(abs(rets[i]) * abs(rets[i - 1]) for i in range(1, n))
    jump_share = max(0.0, min(1.0, 1.0 - bv / rv))
    return jump_share, max_abs


def pin_risk_zscore(spot: float, strike: float, tau_sec: float, sigma: float) -> float | None:
    """Signed standardized distance |log(spot/strike)| / (sigma * sqrt(tau_yr))."""
    if spot <= 0.0 or strike <= 0.0 or tau_sec <= 0.0 or sigma <= 0.0:
        return None
    denom = sigma * math.sqrt(tau_sec / YEAR_SEC)
    if denom <= 1e-12:
        return None
    return math.log(spot / strike) / denom


def is_pin_risk(
    spot: float,
    strike: float,
    tau_sec: float,
    sigma: float,
    *,
    max_tau_sec: float = 900.0,
    max_abs_z: float = 1.25,
) -> bool:
    """True when a digital contract is both close to expiry and near the strike (gamma pin zone)."""
    if tau_sec <= 0.0 or tau_sec > max_tau_sec:
        return False
    z = pin_risk_zscore(spot, strike, tau_sec, sigma)
    if z is None:
        return False
    return abs(z) <= max_abs_z


def realized_vol_from_closes(closes: Sequence[float], interval_sec: float = 60.0) -> float | None:
    if len(closes) < 2 or interval_sec <= 0.0:
        return None
    sum_sq = 0.0
    valid_returns = 0
    for prev, curr in zip(closes, closes[1:]):
        if prev <= 0.0 or curr <= 0.0:
            continue
        r = math.log(curr / prev)
        sum_sq += r * r
        valid_returns += 1
    if valid_returns < 2:
        return None
    return math.sqrt((sum_sq / (valid_returns * interval_sec)) * YEAR_SEC)


def digital_call_prob(
    spot: float,
    strike: float,
    tau_sec: float,
    sigma: float,
    *,
    drift: float = 0.0,
    df: float | None = None,
) -> float:
    if spot <= 0.0:
        raise ValueError(f"non-positive spot: {spot}")
    if strike <= 0.0:
        return 1.0
    if tau_sec <= 0.0 or sigma <= 0.0:
        if spot > strike:
            return 1.0
        if spot < strike:
            return 0.0
        return 0.5
    tau_yr = tau_sec / YEAR_SEC
    vol_sqrt_t = sigma * math.sqrt(tau_yr)
    d2 = (math.log(spot / strike) + (drift - 0.5 * sigma * sigma) * tau_yr) / vol_sqrt_t
    return _dist_cdf(d2, df)


def digital_range_prob(
    spot: float,
    floor_strike: float | None,
    cap_strike: float | None,
    strike_type: str,
    tau_sec: float,
    sigma: float,
    *,
    drift: float = 0.0,
    df: float | None = None,
) -> float:
    if strike_type in ("greater", "greater_or_equal"):
        if floor_strike is None:
            raise ValueError("floor_strike required for greater strike_type")
        return digital_call_prob(spot, floor_strike, tau_sec, sigma, drift=drift, df=df)
    if strike_type in ("less", "less_or_equal"):
        if cap_strike is None:
            raise ValueError("cap_strike required for less strike_type")
        return 1.0 - digital_call_prob(spot, cap_strike, tau_sec, sigma, drift=drift, df=df)
    if strike_type == "between":
        if floor_strike is None or cap_strike is None:
            raise ValueError("floor_strike and cap_strike required for between strike_type")
        p_low = digital_call_prob(spot, floor_strike, tau_sec, sigma, drift=drift, df=df)
        p_high = digital_call_prob(spot, cap_strike, tau_sec, sigma, drift=drift, df=df)
        return max(0.0, min(1.0, p_low - p_high))
    raise ValueError(f"unsupported strike_type: {strike_type!r}")


def digital_delta(
    spot: float,
    strike: float,
    tau_sec: float,
    sigma: float,
    *,
    drift: float = 0.0,
    df: float | None = None,
) -> float:
    if spot <= 0.0 or strike <= 0.0 or tau_sec <= 0.0 or sigma <= 0.0:
        return 0.0
    tau_yr = tau_sec / YEAR_SEC
    vol_sqrt_t = sigma * math.sqrt(tau_yr)
    d2 = (math.log(spot / strike) + (drift - 0.5 * sigma * sigma) * tau_yr) / vol_sqrt_t
    return _dist_pdf(d2, df) / (spot * vol_sqrt_t)


def delta_cancel_threshold_usd(delta: float, max_fair_move: float = 0.01) -> float:
    abs_delta = abs(delta)
    if abs_delta < 1e-12:
        return math.inf
    return max_fair_move / abs_delta


def twap_remaining_average_variance(
    spot: float,
    sigma: float,
    remaining_samples: int,
    sample_dt_sec: float = 1.0,
    pre_window_sec: float = 0.0,
) -> float:
    if spot <= 0.0:
        raise ValueError(f"non-positive spot: {spot}")
    if sigma < 0.0:
        raise ValueError(f"negative sigma: {sigma}")
    if remaining_samples < 0:
        raise ValueError(f"negative remaining_samples: {remaining_samples}")
    if pre_window_sec < 0.0:
        raise ValueError(f"negative pre_window_sec: {pre_window_sec}")
    if remaining_samples == 0 or sigma == 0.0:
        return 0.0
    m = remaining_samples
    spot_var_per_sec = (spot * sigma) ** 2 / YEAR_SEC
    in_window = spot_var_per_sec * sample_dt_sec * ((m + 1) * (2 * m + 1) / (6.0 * m))
    pre_window = spot_var_per_sec * pre_window_sec
    return pre_window + in_window


def twap_full_average_variance(
    spot: float,
    sigma: float,
    observed_samples: int,
    total_samples: int = 60,
    sample_dt_sec: float = 1.0,
    pre_window_sec: float = 0.0,
) -> float:
    if total_samples <= 0:
        raise ValueError(f"non-positive total_samples: {total_samples}")
    if not (0 <= observed_samples <= total_samples):
        raise ValueError(f"observed_samples={observed_samples} out of [0, {total_samples}]")
    remaining = total_samples - observed_samples
    if remaining == 0:
        return 0.0
    var_rem = twap_remaining_average_variance(
        spot,
        sigma,
        remaining,
        sample_dt_sec=sample_dt_sec,
        pre_window_sec=pre_window_sec,
    )
    weight = remaining / total_samples
    return weight * weight * var_rem


@dataclass(frozen=True, slots=True)
class TwapLockInResult:
    prob_yes: float
    expected_twap: float
    required_remaining_avg: float | None
    remaining_avg_std: float
    full_twap_std: float
    observed_samples: int
    remaining_samples: int
    locked_outcome: Literal["yes", "no"] | None
    delta: float
    delta_cancel_usd: float


def _twap_above_prob(
    spot: float,
    threshold: float,
    sigma: float,
    sum_locked: float,
    observed_samples: int,
    total_samples: int,
    *,
    strict_greater: bool,
    sample_dt_sec: float,
    pre_window_sec: float,
    df: float | None,
) -> tuple[float, float | None, float, float, Literal["yes", "no"] | None, float]:
    remaining = total_samples - observed_samples
    if remaining == 0:
        realized = sum_locked / total_samples
        won = realized > threshold if strict_greater else realized >= threshold
        return (1.0 if won else 0.0), None, 0.0, 0.0, ("yes" if won else "no"), 0.0

    req_rem = (total_samples * threshold - sum_locked) / remaining
    var_rem = twap_remaining_average_variance(
        spot,
        sigma,
        remaining,
        sample_dt_sec=sample_dt_sec,
        pre_window_sec=pre_window_sec,
    )
    std_rem = math.sqrt(var_rem)
    std_full = (remaining / total_samples) * std_rem

    if req_rem <= 0.0:
        return 1.0, req_rem, std_rem, std_full, "yes", 0.0

    if std_rem <= 0.0:
        won = spot > req_rem if strict_greater else spot >= req_rem
        return (1.0 if won else 0.0), req_rem, 0.0, 0.0, None, 0.0

    z = (spot - req_rem) / std_rem
    prob = _dist_cdf(z, df)
    delta = _dist_pdf(z, df) / std_rem
    return prob, req_rem, std_rem, std_full, None, delta


def price_twap_settlement(
    spot: float,
    strike: float,
    sigma: float,
    sum_locked: float,
    observed_samples: int,
    total_samples: int = 60,
    *,
    strike_type: str = "greater",
    cap_strike: float | None = None,
    sample_dt_sec: float = 1.0,
    pre_window_sec: float = 0.0,
    df: float | None = None,
    max_fair_move: float = 0.01,
) -> TwapLockInResult:
    if total_samples <= 0:
        raise ValueError(f"non-positive total_samples: {total_samples}")
    if not (0 <= observed_samples <= total_samples):
        raise ValueError(f"observed_samples={observed_samples} out of [0, {total_samples}]")
    if sum_locked < 0.0:
        raise ValueError(f"negative sum_locked: {sum_locked}")
    remaining = total_samples - observed_samples
    expected_twap = (sum_locked + remaining * spot) / total_samples

    if strike_type in ("greater", "greater_or_equal"):
        prob, req_rem, std_rem, std_full, locked, delta = _twap_above_prob(
            spot,
            strike,
            sigma,
            sum_locked,
            observed_samples,
            total_samples,
            strict_greater=(strike_type == "greater"),
            sample_dt_sec=sample_dt_sec,
            pre_window_sec=pre_window_sec,
            df=df,
        )
        return TwapLockInResult(
            prob_yes=prob,
            expected_twap=expected_twap,
            required_remaining_avg=req_rem,
            remaining_avg_std=std_rem,
            full_twap_std=std_full,
            observed_samples=observed_samples,
            remaining_samples=remaining,
            locked_outcome=locked,
            delta=delta,
            delta_cancel_usd=delta_cancel_threshold_usd(delta, max_fair_move),
        )

    if strike_type in ("less", "less_or_equal"):
        p_above, req_rem, std_rem, std_full, locked_above, delta_above = _twap_above_prob(
            spot,
            strike,
            sigma,
            sum_locked,
            observed_samples,
            total_samples,
            strict_greater=(strike_type == "less_or_equal"),
            sample_dt_sec=sample_dt_sec,
            pre_window_sec=pre_window_sec,
            df=df,
        )
        locked: Literal["yes", "no"] | None = None
        if locked_above == "yes":
            locked = "no"
        elif locked_above == "no":
            locked = "yes"
        delta = -delta_above
        return TwapLockInResult(
            prob_yes=1.0 - p_above,
            expected_twap=expected_twap,
            required_remaining_avg=req_rem,
            remaining_avg_std=std_rem,
            full_twap_std=std_full,
            observed_samples=observed_samples,
            remaining_samples=remaining,
            locked_outcome=locked,
            delta=delta,
            delta_cancel_usd=delta_cancel_threshold_usd(delta, max_fair_move),
        )

    if strike_type == "between":
        if cap_strike is None:
            raise ValueError("cap_strike required for between strike_type")
        p_low, req_low, std_rem, std_full, _, d_low = _twap_above_prob(
            spot,
            strike,
            sigma,
            sum_locked,
            observed_samples,
            total_samples,
            strict_greater=False,
            sample_dt_sec=sample_dt_sec,
            pre_window_sec=pre_window_sec,
            df=df,
        )
        p_high, _, _, _, locked_high, d_high = _twap_above_prob(
            spot,
            cap_strike,
            sigma,
            sum_locked,
            observed_samples,
            total_samples,
            strict_greater=True,
            sample_dt_sec=sample_dt_sec,
            pre_window_sec=pre_window_sec,
            df=df,
        )
        prob = max(0.0, min(1.0, p_low - p_high))
        locked_between: Literal["yes", "no"] | None = None
        if remaining == 0:
            locked_between = "yes" if prob > 0.5 else "no"
        elif locked_high == "yes":
            locked_between = "no"
            prob = 0.0
        delta = d_low - d_high
        return TwapLockInResult(
            prob_yes=prob,
            expected_twap=expected_twap,
            required_remaining_avg=req_low,
            remaining_avg_std=std_rem,
            full_twap_std=std_full,
            observed_samples=observed_samples,
            remaining_samples=remaining,
            locked_outcome=locked_between,
            delta=delta,
            delta_cancel_usd=delta_cancel_threshold_usd(delta, max_fair_move),
        )

    raise ValueError(f"unsupported strike_type: {strike_type!r}")


def implied_vol_digital(
    market_prob: float,
    spot: float,
    strike: float,
    tau_sec: float,
    *,
    drift: float = 0.0,
    df: float | None = None,
    vol_low: float = 0.02,
    vol_high: float = 5.0,
) -> float | None:
    if not (0.005 < market_prob < 0.995) or spot <= 0.0 or strike <= 0.0 or tau_sec <= 0.0:
        return None
    if abs(math.log(spot / strike)) < 1e-4:
        return None

    def residual(sig: float) -> float:
        return digital_call_prob(spot, strike, tau_sec, sig, drift=drift, df=df) - market_prob

    f_lo = residual(vol_low)
    f_hi = residual(vol_high)
    if f_lo * f_hi > 0.0:
        return None
    return float(brentq(residual, vol_low, vol_high, xtol=1e-6))


@dataclass(frozen=True, slots=True)
class CryptoMarketQuote:
    ticker: str
    event_ticker: str
    series_ticker: str
    strike_type: str
    floor_strike: float | None
    cap_strike: float | None
    yes_bid: float
    yes_ask: float
    yes_bid_size: float
    yes_ask_size: float
    close_ts: float
    fee_type: str = "quadratic"
    fee_multiplier: float = 1.0
    lip_reward_day: float = 0.0

    @property
    def mid(self) -> float:
        return 0.5 * (self.yes_bid + self.yes_ask)

    @property
    def spread(self) -> float:
        return self.yes_ask - self.yes_bid

    @property
    def is_two_sided(self) -> bool:
        return 0.0 < self.yes_bid < self.yes_ask < 1.0


@dataclass(frozen=True, slots=True)
class StrikeAnomaly:
    kind: Literal[
        "monotonicity_arb",
        "monotonicity_mid",
        "partition_bid_sum",
        "partition_ask_sum",
        "butterfly_kink",
    ]
    event_ticker: str
    tickers: tuple[str, ...]
    edge_usd: float
    description: str


@dataclass(frozen=True, slots=True)
class LipQuoteOpportunity:
    ticker: str
    event_ticker: str
    series_ticker: str
    strike: float
    fair_prob: float
    market_bid: float
    market_ask: float
    edge_vs_mid: float
    delta: float
    delta_cancel_usd: float
    maker_fee_rate: float
    lip_reward_day: float
    implied_vol: float | None
    yes_bid_size: float = 0.0
    yes_ask_size: float = 0.0


@dataclass(frozen=True, slots=True)
class EventVolSurface:
    event_ticker: str
    series_ticker: str
    index_id: IndexId
    spot: float
    tau_sec: float
    realized_vol: float | None
    atm_implied_vol: float | None
    strike_vols: dict[float, float]
    anomalies: list[StrikeAnomaly]
    opportunities: list[LipQuoteOpportunity]


def check_strike_consistency(
    quotes: Sequence[CryptoMarketQuote],
    *,
    max_butterfly_kink: float = 0.05,
) -> list[StrikeAnomaly]:
    anomalies: list[StrikeAnomaly] = []
    by_event: dict[str, list[CryptoMarketQuote]] = {}
    for q in quotes:
        by_event.setdefault(q.event_ticker, []).append(q)

    for event_ticker, group in by_event.items():
        greater_quotes = sorted(
            (q for q in group if q.strike_type in ("greater", "greater_or_equal") and q.floor_strike is not None),
            key=lambda item: float(item.floor_strike or 0.0),
        )
        for lower, higher in zip(greater_quotes, greater_quotes[1:]):
            if lower.yes_ask > 0.0 and higher.yes_bid > lower.yes_ask + 1e-9:
                edge = higher.yes_bid - lower.yes_ask
                anomalies.append(
                    StrikeAnomaly(
                        kind="monotonicity_arb",
                        event_ticker=event_ticker,
                        tickers=(lower.ticker, higher.ticker),
                        edge_usd=edge,
                        description=(
                            f"ask({lower.floor_strike})={lower.yes_ask:.4f} < "
                            f"bid({higher.floor_strike})={higher.yes_bid:.4f}"
                        ),
                    )
                )
            elif lower.is_two_sided and higher.is_two_sided and higher.mid > lower.mid + 1e-9:
                anomalies.append(
                    StrikeAnomaly(
                        kind="monotonicity_mid",
                        event_ticker=event_ticker,
                        tickers=(lower.ticker, higher.ticker),
                        edge_usd=higher.mid - lower.mid,
                        description=(
                            f"mid({lower.floor_strike})={lower.mid:.4f} < "
                            f"mid({higher.floor_strike})={higher.mid:.4f}"
                        ),
                    )
                )

        liquid_greater = [q for q in greater_quotes if q.is_two_sided and 0.02 <= q.mid <= 0.98]
        for q1, q2, q3 in zip(liquid_greater, liquid_greater[1:], liquid_greater[2:]):
            k1 = float(q1.floor_strike or 0.0)
            k2 = float(q2.floor_strike or 0.0)
            k3 = float(q3.floor_strike or 0.0)
            if not (k1 < k2 < k3):
                continue
            weight = (k2 - k1) / (k3 - k1)
            interp = q1.mid + weight * (q3.mid - q1.mid)
            kink = abs(q2.mid - interp)
            if kink > max_butterfly_kink and (q2.mid > q1.mid or q2.mid < q3.mid or kink > max(q1.spread, q2.spread, q3.spread) + max_butterfly_kink):
                anomalies.append(
                    StrikeAnomaly(
                        kind="butterfly_kink",
                        event_ticker=event_ticker,
                        tickers=(q1.ticker, q2.ticker, q3.ticker),
                        edge_usd=kink,
                        description=f"mid({k2})={q2.mid:.4f} vs linear_interp={interp:.4f}",
                    )
                )

        has_partition = any(q.strike_type == "between" for q in group)
        if has_partition and len(group) >= 3:
            bid_sum = sum(q.yes_bid for q in group)
            ask_sum = sum(q.yes_ask for q in group if q.yes_ask > 0.0)
            if bid_sum > 1.0 + 1e-6:
                anomalies.append(
                    StrikeAnomaly(
                        kind="partition_bid_sum",
                        event_ticker=event_ticker,
                        tickers=tuple(q.ticker for q in group),
                        edge_usd=bid_sum - 1.0,
                        description=f"sum(yes_bid)={bid_sum:.4f} > 1.0",
                    )
                )
            if all(q.yes_ask > 0.0 for q in group) and ask_sum < 1.0 - 1e-6:
                anomalies.append(
                    StrikeAnomaly(
                        kind="partition_ask_sum",
                        event_ticker=event_ticker,
                        tickers=tuple(q.ticker for q in group),
                        edge_usd=1.0 - ask_sum,
                        description=f"sum(yes_ask)={ask_sum:.4f} < 1.0",
                    )
                )

    return anomalies


def fetch_constituent_spot(
    asset: AssetSymbol,
    http: httpx.Client | None = None,
) -> tuple[float, dict[str, float]]:
    owns = http is None
    client = http or httpx.Client(timeout=10.0, headers={"User-Agent": "pmbot/0.1"})
    venues: dict[str, float] = {}
    kraken_pair = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD"}[asset]
    bitstamp_pair = {"BTC": "btcusd", "ETH": "ethusd", "SOL": "solusd"}[asset]
    gemini_pair = {"BTC": "btcusd", "ETH": "ethusd", "SOL": "solusd"}[asset]
    try:
        try:
            r = client.get(f"https://api.coinbase.com/v2/prices/{asset}-USD/spot")
            if r.status_code == 200:
                venues["coinbase"] = float(r.json()["data"]["amount"])
        except Exception:
            pass
        try:
            r = client.get(f"https://api.kraken.com/0/public/Ticker?pair={kraken_pair}")
            if r.status_code == 200:
                res = r.json().get("result") or {}
                if res:
                    first = next(iter(res.values()))
                    venues["kraken"] = 0.5 * (float(first["b"][0]) + float(first["a"][0]))
        except Exception:
            pass
        try:
            r = client.get(f"https://www.bitstamp.net/api/v2/ticker/{bitstamp_pair}/")
            if r.status_code == 200:
                d = r.json()
                venues["bitstamp"] = 0.5 * (float(d["bid"]) + float(d["ask"]))
        except Exception:
            pass
        try:
            r = client.get(f"https://api.gemini.com/v1/pubticker/{gemini_pair}")
            if r.status_code == 200:
                d = r.json()
                venues["gemini"] = 0.5 * (float(d["bid"]) + float(d["ask"]))
        except Exception:
            pass
    finally:
        if owns:
            client.close()

    if not venues:
        raise RuntimeError(f"failed to fetch any constituent spot price for {asset}")
    return statistics.median(venues.values()), venues


def fetch_coinbase_realized_vol(
    asset: AssetSymbol,
    minutes: int = 180,
    http: httpx.Client | None = None,
) -> float | None:
    owns = http is None
    client = http or httpx.Client(timeout=10.0, headers={"User-Agent": "pmbot/0.1"})
    try:
        r = client.get(
            f"https://api.exchange.coinbase.com/products/{asset}-USD/candles",
            params={"granularity": 60},
        )
        if r.status_code != 200:
            return None
        rows = sorted(r.json(), key=lambda row: row[0])[-minutes:]
        closes = [float(row[4]) for row in rows]
        return realized_vol_from_closes(closes, interval_sec=60.0)
    finally:
        if owns:
            client.close()


def _parse_iso_ts(raw: str | None) -> float:
    if not raw:
        return 0.0
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def evaluate_event_surface(
    quotes: Sequence[CryptoMarketQuote],
    spot: float,
    now_ts: float,
    *,
    realized_vol: float | None = None,
    df: float | None = 6.0,
    max_fair_move: float = 0.01,
    min_edge: float = 0.015,
) -> EventVolSurface:
    if not quotes:
        raise ValueError("quotes must be non-empty")
    first = quotes[0]
    index_id = SERIES_TO_INDEX.get(first.series_ticker, "BRTI")
    tau_sec = max(0.0, first.close_ts - now_ts)

    strike_vols: dict[float, float] = {}
    for q in quotes:
        if q.strike_type in ("greater", "greater_or_equal") and q.floor_strike is not None and q.is_two_sided:
            if 0.05 <= q.mid <= 0.95 and q.spread <= 0.08:
                iv = implied_vol_digital(q.mid, spot, q.floor_strike, tau_sec, df=df)
                if iv is not None:
                    strike_vols[q.floor_strike] = iv

    atm_iv: float | None = None
    if strike_vols:
        near_atm = sorted(strike_vols.items(), key=lambda kv: abs(kv[0] - spot))[:5]
        atm_iv = statistics.median(v for _, v in near_atm)

    sigma_model = realized_vol if realized_vol is not None else atm_iv
    anomalies = check_strike_consistency(quotes)
    opportunities: list[LipQuoteOpportunity] = []

    if sigma_model is not None and tau_sec > 0.0:
        for q in quotes:
            if q.strike_type not in ("greater", "greater_or_equal") or q.floor_strike is None:
                continue
            strike = q.floor_strike
            fair = digital_call_prob(spot, strike, tau_sec, sigma_model, df=df)
            delta = digital_delta(spot, strike, tau_sec, sigma_model, df=df)
            cancel_usd = delta_cancel_threshold_usd(delta, max_fair_move)
            m_fee = fee_rate(True, q.fee_type, q.fee_multiplier)
            edge = fair - q.mid if q.is_two_sided else 0.0
            if (q.is_two_sided and abs(edge) >= min_edge) or (q.lip_reward_day > 0.0 and m_fee == 0.0):
                opportunities.append(
                    LipQuoteOpportunity(
                        ticker=q.ticker,
                        event_ticker=q.event_ticker,
                        series_ticker=q.series_ticker,
                        strike=strike,
                        fair_prob=fair,
                        market_bid=q.yes_bid,
                        market_ask=q.yes_ask,
                        edge_vs_mid=edge,
                        delta=delta,
                        delta_cancel_usd=cancel_usd,
                        maker_fee_rate=m_fee,
                        lip_reward_day=q.lip_reward_day,
                        implied_vol=strike_vols.get(strike),
                        yes_bid_size=q.yes_bid_size,
                        yes_ask_size=q.yes_ask_size,
                    )
                )

    opportunities.sort(key=lambda item: (item.lip_reward_day > 0.0, abs(item.edge_vs_mid)), reverse=True)
    return EventVolSurface(
        event_ticker=first.event_ticker,
        series_ticker=first.series_ticker,
        index_id=index_id,
        spot=spot,
        tau_sec=tau_sec,
        realized_vol=realized_vol,
        atm_implied_vol=atm_iv,
        strike_vols=strike_vols,
        anomalies=anomalies,
        opportunities=opportunities,
    )


def scan_live_crypto(
    client: KalshiClient | None = None,
    *,
    series_tickers: Sequence[str] = ("KXBTCD", "KXETHD", "KXSOLD"),
    include_lip: bool = True,
    df: float | None = 6.0,
    max_fair_move: float = 0.01,
    min_edge: float = 0.015,
) -> list[EventVolSurface]:
    owns_client = client is None
    kalshi = client or KalshiClient()
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
    surfaces: list[EventVolSurface] = []

    try:
        programs: dict[str, Program] = load_programs(kalshi) if include_lip else {}
        spot_cache: dict[AssetSymbol, float] = {}
        rvol_cache: dict[AssetSymbol, float | None] = {}

        with httpx.Client(timeout=10.0, headers={"User-Agent": "pmbot/0.1"}) as http:
            for series_ticker in series_tickers:
                index_id = SERIES_TO_INDEX.get(series_ticker, "BRTI")
                asset = INDEX_TO_ASSET[index_id]
                if asset not in spot_cache:
                    spot_cache[asset], _ = fetch_constituent_spot(asset, http=http)
                    rvol_cache[asset] = fetch_coinbase_realized_vol(asset, http=http)

                series_fee_type = "quadratic"
                series_fee_mult = 1.0
                try:
                    series_meta = kalshi.get(f"/series/{series_ticker}").get("series") or {}
                    series_fee_type = series_meta.get("fee_type") or "quadratic"
                    series_fee_mult = float(series_meta.get("fee_multiplier") or 1.0)
                except Exception:
                    pass

                for event in kalshi.events(status="open", series_ticker=series_ticker, with_nested_markets=True):
                    quotes: list[CryptoMarketQuote] = []
                    for m in event.get("markets") or []:
                        if m.get("status") != "active":
                            continue
                        prog = programs.get(m["ticker"])
                        quotes.append(
                            CryptoMarketQuote(
                                ticker=m["ticker"],
                                event_ticker=event["event_ticker"],
                                series_ticker=series_ticker,
                                strike_type=m.get("strike_type") or "",
                                floor_strike=float(m["floor_strike"]) if m.get("floor_strike") is not None else None,
                                cap_strike=float(m["cap_strike"]) if m.get("cap_strike") is not None else None,
                                yes_bid=dollars(m.get("yes_bid_dollars")),
                                yes_ask=dollars(m.get("yes_ask_dollars")),
                                yes_bid_size=count(m.get("yes_bid_size_fp")),
                                yes_ask_size=count(m.get("yes_ask_size_fp")),
                                close_ts=_parse_iso_ts(m.get("close_time")),
                                fee_type=series_fee_type,
                                fee_multiplier=series_fee_mult,
                                lip_reward_day=prog.reward_day if prog else 0.0,
                            )
                        )
                    if quotes:
                        surfaces.append(
                            evaluate_event_surface(
                                quotes,
                                spot_cache[asset],
                                now_ts,
                                realized_vol=rvol_cache[asset],
                                df=df,
                                max_fair_move=max_fair_move,
                                min_edge=min_edge,
                            )
                        )
    finally:
        if owns_client:
            kalshi.close()

    return surfaces
