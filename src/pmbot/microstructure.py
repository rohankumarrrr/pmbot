"""Prediction-market microstructure primitives for SBE quoting & shields.

Implements four literature-backed, zero-dependency, microsecond-latency tools:
1. Signed-Flow VPIN (Bartlett & O'Hara, Apr 2026) on Kalshi's native signed
   SBE trade stream (`taker_side` in {"yes", "no"}).
2. Logit-Space Binary Reservation Pricing (Feil & Nendel, Jul 2026) so
   inventory shading scales naturally by p*(1-p) and compresses near 0 and 1.
3. 1D Exact Monotone-Decreasing Isotonic Projection (PAVA) for threshold
   ladders (e.g. KXBTCD, KXEUIDCEPA-27-*) and Euclidean Simplex Projection
   (Duchi et al. 2008) for mutually exclusive bracket partitions (KXHIGH*).
4. Cross-strike consistency / anomaly diagnostics built on (3).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Literal, Sequence

TakerSide = Literal["yes", "no"]
ConsistencyMode = Literal["decreasing", "simplex"]

_PROB_EPS = 1e-6


def logit(p: float, *, eps: float = _PROB_EPS) -> float:
    """Log-odds transform clipped safely away from {0, 1}."""
    clipped = min(1.0 - eps, max(eps, float(p)))
    return math.log(clipped / (1.0 - clipped))


def sigmoid(x: float) -> float:
    """Numerically stable logistic sigmoid."""
    if x >= 0.0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def logit_reservation_price(
    mid: float,
    net_yes_inventory: float,
    *,
    gamma: float = 0.004,
    eps: float = _PROB_EPS,
) -> float:
    """Feil & Nendel (2026) binary reservation price in latent logit space.

    r = sigmoid(logit(mid) - gamma * q)

    - Positive `net_yes_inventory` (long YES) lowers the reservation price so
      the maker bids less aggressively for YES and shades NO / asks lower.
    - Because d(sigmoid)/dx = p*(1-p), inventory shading is strongest near
      0.50 (maximum binary variance) and smoothly compresses toward 0 near
      the {0, 1} settlement boundaries.
    """
    if gamma < 0.0:
        raise ValueError(f"gamma must be non-negative, got {gamma}")
    return sigmoid(logit(mid, eps=eps) - gamma * float(net_yes_inventory))


def linear_reservation_price(
    mid: float,
    net_yes_inventory: float,
    *,
    gamma_linear: float = 0.001,
    eps: float = _PROB_EPS,
) -> float:
    """Standard linear Avellaneda-Stoikov reservation price clipped to (0, 1)."""
    if gamma_linear < 0.0:
        raise ValueError(f"gamma_linear must be non-negative, got {gamma_linear}")
    return min(1.0 - eps, max(eps, float(mid) - gamma_linear * float(net_yes_inventory)))


@dataclass(slots=True)
class SignedFlowVPIN:
    """Volume-synchronized probability of informed trading on signed SBE trades.

    Unlike equity CLOBs where trade direction must be inferred (~59% accuracy),
    Kalshi's SBE trade stream provides exact `taker_side` ("yes" or "no").
    Each completed volume bucket of size `bucket_volume` records:
      - |V_yes - V_no| / bucket_volume  (unsigned order-flow toxicity)
      - (V_yes - V_no) / bucket_volume  (signed YES-pressure imbalance)
    """

    bucket_volume: float = 100.0
    window_buckets: int = 10
    _abs_imbalances: deque[float] = field(default_factory=deque)
    _signed_imbalances: deque[float] = field(default_factory=deque)
    _cur_yes: float = 0.0
    _cur_no: float = 0.0
    _completed_buckets: int = 0
    _total_volume: float = 0.0

    def __post_init__(self) -> None:
        if self.bucket_volume <= 0.0:
            raise ValueError(f"bucket_volume must be positive, got {self.bucket_volume}")
        if self.window_buckets < 1:
            raise ValueError(f"window_buckets must be >= 1, got {self.window_buckets}")

    def update(self, taker_side: TakerSide, size: float) -> float | None:
        """Consume a signed trade and return updated VPIN (or None before 1st bucket)."""
        if taker_side not in ("yes", "no"):
            raise ValueError(f"taker_side must be 'yes' or 'no', got {taker_side!r}")
        remaining = float(size)
        if remaining <= 0.0:
            return self.vpin

        self._total_volume += remaining
        while remaining > 1e-12:
            filled = self._cur_yes + self._cur_no
            space = self.bucket_volume - filled
            take = min(remaining, space)
            if taker_side == "yes":
                self._cur_yes += take
            else:
                self._cur_no += take
            remaining -= take

            if (self._cur_yes + self._cur_no) >= self.bucket_volume - 1e-9:
                signed = (self._cur_yes - self._cur_no) / self.bucket_volume
                self._abs_imbalances.append(abs(signed))
                self._signed_imbalances.append(signed)
                while len(self._abs_imbalances) > self.window_buckets:
                    self._abs_imbalances.popleft()
                    self._signed_imbalances.popleft()
                self._cur_yes = 0.0
                self._cur_no = 0.0
                self._completed_buckets += 1
        return self.vpin

    @property
    def completed_buckets(self) -> int:
        return self._completed_buckets

    @property
    def ready(self) -> bool:
        return len(self._abs_imbalances) >= self.window_buckets

    @property
    def vpin(self) -> float | None:
        """Rolling mean |V_yes - V_no| / V across completed buckets (None if 0 buckets)."""
        if not self._abs_imbalances:
            return None
        return sum(self._abs_imbalances) / len(self._abs_imbalances)

    @property
    def signed_imbalance(self) -> float | None:
        """Rolling mean (V_yes - V_no) / V in [-1, 1] (+1 = pure YES buying)."""
        if not self._signed_imbalances:
            return None
        return sum(self._signed_imbalances) / len(self._signed_imbalances)

    def toxic_for_side(
        self,
        maker_side: TakerSide,
        *,
        vpin_threshold: float = 0.70,
        min_buckets: int | None = None,
        directional: bool = True,
    ) -> bool:
        """Return True if signed order flow is toxic for a passive maker on `maker_side`.

        A passive YES bidder gets run over by aggressive NO takers (`signed_imbalance < 0`,
        i.e. selling YES); a passive NO bidder gets run over by aggressive YES takers
        (`signed_imbalance > 0`). When `directional=False`, triggers on unsigned VPIN alone.
        """
        req = self.window_buckets if min_buckets is None else min_buckets
        if len(self._abs_imbalances) < req:
            return False
        v = self.vpin
        if v is None or v < vpin_threshold:
            return False
        if not directional:
            return True
        s = self.signed_imbalance or 0.0
        if maker_side == "yes":
            return s <= -0.5 * vpin_threshold
        return s >= 0.5 * vpin_threshold


def project_monotone_decreasing(values: Sequence[float], weights: Sequence[float] | None = None) -> list[float]:
    """Exact O(K) weighted L2 projection onto p_0 >= p_1 >= ... >= p_{K-1} (PAVA).

    Clips output into [0, 1] for probability ladders (e.g. P(X > T_k) ordered by
    increasing threshold T_0 < T_1 < ... < T_{K-1}).
    """
    n = len(values)
    if n == 0:
        return []
    w_seq = [1.0] * n if weights is None else [max(1e-12, float(w)) for w in weights]
    if len(w_seq) != n:
        raise ValueError("weights length must match values length")

    # Stack of pooled blocks: [weighted_sum, total_weight, count]
    blocks: list[list[float]] = []
    for val, w in zip(values, w_seq):
        v = min(1.0, max(0.0, float(val)))
        blocks.append([v * w, w, 1.0])
        while len(blocks) >= 2:
            prev_mean = blocks[-2][0] / blocks[-2][1]
            curr_mean = blocks[-1][0] / blocks[-1][1]
            if prev_mean < curr_mean:
                last = blocks.pop()
                blocks[-1][0] += last[0]
                blocks[-1][1] += last[1]
                blocks[-1][2] += last[2]
            else:
                break

    out: list[float] = []
    for w_sum, w_tot, cnt in blocks:
        mean = min(1.0, max(0.0, w_sum / w_tot))
        out.extend([mean] * int(cnt))
    return out


def project_simplex(values: Sequence[float], *, total: float = 1.0) -> list[float]:
    """Exact O(K log K) Euclidean projection onto {p >= 0, sum(p) = total} (Duchi et al. 2008)."""
    n = len(values)
    if n == 0:
        return []
    if total <= 0.0:
        raise ValueError(f"simplex total must be positive, got {total}")
    u = sorted((float(v) for v in values), reverse=True)
    cssv = 0.0
    rho = -1
    theta = 0.0
    for idx, val in enumerate(u):
        cssv += val
        t = (cssv - total) / (idx + 1)
        if val - t > 0.0:
            rho = idx
            theta = t
    if rho < 0:
        return [total / n] * n
    return [max(0.0, float(v) - theta) for v in values]


@dataclass(frozen=True, slots=True)
class CrossStrikeConsistency:
    mode: ConsistencyMode
    raw_probs: tuple[float, ...]
    projected_probs: tuple[float, ...]
    residuals: tuple[float, ...]
    max_abs_violation: float
    l1_violation: float
    raw_sum: float


def cross_strike_consistency(
    probs: Sequence[float],
    *,
    mode: ConsistencyMode = "decreasing",
    weights: Sequence[float] | None = None,
) -> CrossStrikeConsistency:
    """Measure and project marginal-polytope violations on a 1D event family.

    - `mode="decreasing"`: nested threshold ladder P(T_0) >= P(T_1) >= ... >= P(T_{K-1}).
    - `mode="simplex"`: mutually exclusive exhaustive partition sum(p_i) = 1, p_i >= 0.
    """
    raw = tuple(float(p) for p in probs)
    if mode == "decreasing":
        proj = tuple(project_monotone_decreasing(raw, weights=weights))
    elif mode == "simplex":
        proj = tuple(project_simplex(raw, total=1.0))
    else:
        raise ValueError(f"unsupported consistency mode: {mode!r}")
    residuals = tuple(r - p for r, p in zip(raw, proj))
    abs_res = [abs(x) for x in residuals]
    return CrossStrikeConsistency(
        mode=mode,
        raw_probs=raw,
        projected_probs=proj,
        residuals=residuals,
        max_abs_violation=max(abs_res) if abs_res else 0.0,
        l1_violation=sum(abs_res),
        raw_sum=sum(raw),
    )


__all__ = [
    "ConsistencyMode",
    "CrossStrikeConsistency",
    "SignedFlowVPIN",
    "TakerSide",
    "cross_strike_consistency",
    "linear_reservation_price",
    "logit",
    "logit_reservation_price",
    "project_monotone_decreasing",
    "project_simplex",
    "sigmoid",
]
