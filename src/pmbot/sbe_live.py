"""Production SBE Multi-Engine Live Execution Runner & Hard Risk Circuit Breakers.

Built to mirror `config/gates.yaml` (Gate 2) for a phased real-money launch on a
dedicated subaccount, while ALSO supporting `env="demo"` for full risk-guard,
kill-switch, and forced-restart verification drills before real capital is deployed.

Hard Safety Invariants (cannot be bypassed at runtime):
  1. Double Opt-In for Production (`PROD`): Refuses to connect to `PROD` unless
     `confirm_live=True` is passed explicitly AND `bankroll_usd` is bounded within
     Gate 2 limits (`0 < bankroll_usd <= 1000.0`).
  2. Durable Peak-Drawdown Halt (`max_drawdown = 0.20` default): Persisted in
     SQLite (`sbe_live_state`). Once tripped, deletes all owned `order_group_id`s,
     cancels remaining `sbel-` orders, and refuses to quote across restarts until
     explicitly cleared by `pmbot sbe-live-resume`. A bot that halted while running
     then creates new order groups before its first order; one that was started
     halted stays read-only until it is restarted. The command says which it is.
  3. Daily-Loss Halt (`daily_loss_limit = 0.08` of UTC start-of-day equity):
     Cancels all opening orders and halts opening quotes until explicitly resumed
     or next UTC day (if peak-drawdown was not breached).
  4. Consecutive Reconciliation-Drift Halt (`max_consecutive_drift = 2`):
     Two consecutive REST-vs-WS parity mismatches trip a durable halt and wipe
     all owned order groups.
  5. Per-Shard Server-Side Order Groups: Separate `order_group_id` on shard 0
     (Engine 1 LIP + Engine 4 Weather) and shard 2 (Engine 3 Crypto) so rolling
     15s contract caps isolate each shard cleanly. An order whose shard has no group
     is not sent.
  6. Fail-Closed 0% Maker-Fee Guard: Checks `/series/fee_changes` and
     `/series/{ticker}` at startup and every 6h; blocks quoting on any violation.
  7. Never calls account-wide `cancel_all()`; only touches `sbel-` client orders
     and owned `order_group_id`s.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import signal
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .kalshi.async_exec import AsyncKalshiExecutor, DEMO, PROD
from .kalshi.client import KalshiClient, dollars
from .kalshi.ws import KalshiSBEStream
from .sbe_demo import (
    DemoGateConfig,
    SBEDemoGateRunner,
    _DaemonThreadExecutor,
)

DEFAULT_LIVE_DB = "data/sbe_live.sqlite"
DEFAULT_LIVE_KEY_DIR = "~/.config/pmbot/sbe_live"
SBE_LIVE_CLIENT_PREFIX = "sbel-"
MAX_GATE2_BANKROLL_USD = 1000.0

LIVE_RISK_SCHEMA = """
CREATE TABLE IF NOT EXISTS sbe_live_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sbe_live_equity (
    ts REAL PRIMARY KEY,
    cash_usd REAL NOT NULL,
    shard0_cash_usd REAL NOT NULL,
    shard2_cash_usd REAL NOT NULL,
    positions_marked_usd REAL NOT NULL,
    equity_usd REAL NOT NULL,
    peak_equity_usd REAL NOT NULL,
    day_start_equity_usd REAL NOT NULL,
    halted_reason TEXT
);
"""


@dataclass(slots=True)
class LiveSBEConfig:
    env: Literal["demo", "prod"] = "demo"
    confirm_live: bool = False
    db_path: str = DEFAULT_LIVE_DB
    key_dir: str = DEFAULT_LIVE_KEY_DIR
    subaccount: int | None = None
    bankroll_usd: float = 500.0
    capital_fraction: float = 0.70
    max_quote_usd: float | None = None
    min_free_cash_usd: float | None = None
    # Hard Gate 2 risk limits
    max_drawdown: float = 0.20
    daily_loss_limit: float = 0.08
    max_consecutive_drift: int = 2
    # Per-shard rolling 15s order-group contract limits
    shard0_group_contracts_limit: int = 250
    shard2_group_contracts_limit: int = 100
    # Phased engine switches (live mix: Weather + NO-only LIP; RFQ off; crypto off until proven on demo)
    enable_weather: bool = True
    enable_lip: bool = True
    enable_crypto: bool = False
    enable_rfq: bool = False
    # Per-engine quote caps
    max_lp_quotes: int = 8
    max_closing_offers: int = 24
    weather_max_quotes: int = 6
    crypto_max_quotes: int = 4
    contracts_per_side: int = 50
    min_contracts: int = 2
    # Engine 1 strictly NO-only opening LIP quotes + quietness (closing offers still use YES when unwinding NO)
    prefer_no_side: bool = True
    lp_no_only: bool = True
    lp_max_markets_per_family: int = 1
    lp_exclude_families: tuple[str, ...] = (
        "KXRT-",
        "KXTRUTHSOCIAL-",
        "KXAPRPOTUS-",
        "KXTRUMPPHOTO-",
    )
    yes_yield_multiplier: float = 3.0
    max_volume_24h: float = 2000.0
    max_day_move: float = 0.08
    min_entry_quiet_s: float = 300.0
    # Engine 3 BTC-only replay-validated gates
    crypto_assets: tuple[str, ...] = ("BTC",)
    crypto_min_rvol: float = 0.80
    crypto_pin_max_tau_s: float = 1800.0
    crypto_pin_max_abs_z: float = 2.0
    crypto_max_monotone_viol: float = 0.05
    # Engine 4 late-day ASOS high-temp series
    weather_series: tuple[str, ...] = (
        "KXHIGHNY",
        "KXHIGHCHI",
        "KXHIGHMIA",
        "KXHIGHAUS",
        "KXHIGHLAX",
        "KXHIGHDEN",
        "KXHIGHPHIL",
        "KXHIGHTATL",
        "KXHIGHTBOS",
        "KXHIGHTDAL",
        "KXHIGHTDC",
        "KXHIGHTHOU",
    )
    weather_max_remaining_hours: float = 6.0
    weather_open_max_remaining_hours: float = 2.0
    weather_min_ev: float = 0.01
    weather_min_bid: float = 0.85
    weather_max_bid: float = 0.98
    weather_max_quotes_per_event: int = 1
    weather_cli_rounding_buffer_f: float = 1.0
    weather_max_market_disagreement: float = 0.12
    weather_max_ladder_disagreement: float | None = None
    duration_s: float | None = None
    watched_zero_fee_series: tuple[str, ...] = (
        "KXBTCD",
        "KXBTC",
        "KXHIGHNY",
        "KXHIGHCHI",
        "KXHIGHMIA",
        "KXHIGHAUS",
        "KXHIGHLAX",
        "KXHIGHDEN",
        "KXHIGHPHIL",
        "KXHIGHTATL",
        "KXHIGHTBOS",
        "KXHIGHTDAL",
        "KXHIGHTDC",
        "KXHIGHTHOU",
    )

    def __post_init__(self) -> None:
        if self.max_quote_usd is None or self.max_quote_usd <= 0.0:
            # Cap single-quote exposure at 6% of bankroll (<= $25), staying safely below the 8% daily-loss halt.
            self.max_quote_usd = min(25.0, max(5.0, round(self.bankroll_usd * 0.06, 2)))
        if self.min_free_cash_usd is None or self.min_free_cash_usd < 0.0:
            self.min_free_cash_usd = max(25.0, round(self.bankroll_usd * 0.20, 2))


class LiveRiskGuard:
    """Durable SQLite-backed Gate 2 risk state machine for SBE live execution."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        initial_bankroll_usd: float,
        max_drawdown: float = 0.20,
        daily_loss_limit: float = 0.08,
        max_consecutive_drift: int = 2,
    ) -> None:
        if initial_bankroll_usd <= 0.0:
            raise ValueError("initial_bankroll_usd must be positive")
        if not (0.0 < max_drawdown < 1.0):
            raise ValueError("max_drawdown must be in (0, 1)")
        if not (0.0 < daily_loss_limit < 1.0):
            raise ValueError("daily_loss_limit must be in (0, 1)")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.db_path, timeout=30.0)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(LIVE_RISK_SCHEMA)
        self.con.commit()

        self.initial_bankroll_usd = float(initial_bankroll_usd)
        self.max_drawdown = float(max_drawdown)
        self.daily_loss_limit = float(daily_loss_limit)
        self.max_consecutive_drift = int(max_consecutive_drift)

        if self._get_state("peak_equity_usd") is None:
            self._set_state("peak_equity_usd", self.initial_bankroll_usd)
        if self._get_state("consecutive_drift") is None:
            self._set_state("consecutive_drift", 0)
        if self._get_state("consecutive_equity_breaches") is None:
            self._set_state("consecutive_equity_breaches", 0)
        self.con.commit()

    def close(self) -> None:
        self.con.commit()
        self.con.close()

    def _get_state(self, key: str, default: Any = None) -> Any:
        row = self.con.execute("SELECT value FROM sbe_live_state WHERE key = ?", [key]).fetchone()
        if row is None:
            return default
        return json.loads(row["value"])

    def _set_state(self, key: str, value: Any, ts: float | None = None) -> None:
        now = time.time() if ts is None else float(ts)
        self.con.execute(
            """INSERT INTO sbe_live_state (key, value, updated_ts) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_ts=excluded.updated_ts""",
            [key, json.dumps(value), now],
        )

    @property
    def halted_reason(self) -> str | None:
        val = self._get_state("halted_reason")
        return str(val) if val else None

    @property
    def peak_equity_usd(self) -> float:
        return float(self._get_state("peak_equity_usd", self.initial_bankroll_usd))

    @property
    def consecutive_drift(self) -> int:
        return int(self._get_state("consecutive_drift", 0))

    @property
    def consecutive_equity_breaches(self) -> int:
        return int(self._get_state("consecutive_equity_breaches", 0))

    def halt(self, reason: str, *, ts: float | None = None) -> str:
        if not self.halted_reason:
            self._set_state("halted_reason", reason, ts=ts)
            self._set_state("halted_ts", time.time() if ts is None else float(ts), ts=ts)
            self.con.commit()
        return self.halted_reason or reason

    def resume(self, *, why: str = "manual_resume", ts: float | None = None) -> None:
        self._set_state("halted_reason", None, ts=ts)
        self._set_state("consecutive_drift", 0, ts=ts)
        self._set_state("consecutive_equity_breaches", 0, ts=ts)
        self._set_state("last_resume_why", why, ts=ts)
        self.con.commit()

    def record_start(self, *, halted: bool) -> None:
        self._set_state("started_halted", halted)
        self.con.commit()

    @property
    def restart_to_trade(self) -> bool:
        return bool(self._get_state("started_halted", True))

    def record_reconcile_drift(self, drift: int, *, ts: float | None = None) -> str | None:
        if drift > 0:
            streak = self.consecutive_drift + 1
            self._set_state("consecutive_drift", streak, ts=ts)
            self.con.commit()
            if streak >= self.max_consecutive_drift:
                return self.halt(
                    f"reconcile_drift: {streak} consecutive checks with drift={drift}",
                    ts=ts,
                )
        else:
            if self.consecutive_drift != 0:
                self._set_state("consecutive_drift", 0, ts=ts)
                self.con.commit()
        return self.halted_reason

    def evaluate_equity(
        self,
        *,
        shard0_cash_usd: float,
        shard2_cash_usd: float,
        positions_marked_usd: float,
        now_ts: float | None = None,
        allow_single_tick_confirmation: bool = False,
    ) -> str | None:
        ts = time.time() if now_ts is None else float(now_ts)
        cash_total = round(float(shard0_cash_usd) + float(shard2_cash_usd), 4)
        equity = round(cash_total + float(positions_marked_usd), 4)

        peak = max(self.peak_equity_usd, equity)
        self._set_state("peak_equity_usd", peak, ts=ts)

        utc_day = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")
        stored_day = self._get_state("utc_day")
        day_start = self._get_state("day_start_equity_usd")
        if stored_day != utc_day or day_start is None:
            day_start = equity
            self._set_state("utc_day", utc_day, ts=ts)
            self._set_state("day_start_equity_usd", day_start, ts=ts)
        day_start_f = float(day_start)

        reason = self.halted_reason
        dd_floor = round(peak * (1.0 - self.max_drawdown), 4)
        day_floor = round(day_start_f * (1.0 - self.daily_loss_limit), 4)
        breach_reason: str | None = None
        if peak > 0.0 and equity < dd_floor:
            breach_reason = (
                f"drawdown: equity {equity:.2f} < floor {dd_floor:.2f} "
                f"({self.max_drawdown*100:.0f}% below peak {peak:.2f})"
            )
        elif day_start_f > 0.0 and equity < day_floor:
            breach_reason = (
                f"daily_loss: equity {equity:.2f} < day floor {day_floor:.2f} "
                f"({self.daily_loss_limit*100:.0f}% below {day_start_f:.2f})"
            )

        if not reason:
            if breach_reason is None:
                if self.consecutive_equity_breaches != 0:
                    self._set_state("consecutive_equity_breaches", 0, ts=ts)
            else:
                streak = self.consecutive_equity_breaches + 1
                self._set_state("consecutive_equity_breaches", streak, ts=ts)
                if not (allow_single_tick_confirmation and streak < 2):
                    reason = self.halt(breach_reason, ts=ts)

        self.con.execute(
            """INSERT OR REPLACE INTO sbe_live_equity
               (ts, cash_usd, shard0_cash_usd, shard2_cash_usd, positions_marked_usd,
                equity_usd, peak_equity_usd, day_start_equity_usd, halted_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [ts, cash_total, shard0_cash_usd, shard2_cash_usd, positions_marked_usd, equity, peak, day_start_f, reason],
        )
        self.con.commit()
        return reason

    def status(self) -> dict[str, Any]:
        eq = self.con.execute("SELECT * FROM sbe_live_equity ORDER BY ts DESC LIMIT 1").fetchone()
        return {
            "halted_reason": self.halted_reason,
            "peak_equity_usd": self.peak_equity_usd,
            "consecutive_drift": self.consecutive_drift,
            "max_drawdown": self.max_drawdown,
            "daily_loss_limit": self.daily_loss_limit,
            "max_consecutive_drift": self.max_consecutive_drift,
            "latest_equity": dict(eq) if eq else None,
        }


class SBELiveRunner:
    """Production-ready SBE multi-engine runner with hard Gate 2 risk circuit breakers.

    Delegates core SBE execution plumbing to `SBEDemoGateRunner` mechanics while
    adding:
      - Strict `PROD` double opt-in & Gate 2 bankroll ceiling (`<= $1,000`).
      - Durable `LiveRiskGuard` (20% drawdown, 8% daily loss, 2x drift halt).
      - Per-shard `order_group_id` lifecycle (`shard 0` and `shard 2`).
      - Engine enable switches (`enable_weather`, `enable_lip`, `enable_crypto`).
        Crypto is off unless `--crypto` is given, and stays off on prod until a crypto
        order has been placed and tracked correctly on demo. Turning it on is the
        owner's decision.
      - `sbel-` client-order-id isolation.
    """

    def __init__(
        self,
        cfg: LiveSBEConfig,
        *,
        sync_client: KalshiClient | None = None,
        executor: AsyncKalshiExecutor | None = None,
    ) -> None:
        if cfg.env == "prod":
            if not cfg.confirm_live:
                raise PermissionError(
                    "SBELiveRunner refuses PROD without explicit confirm_live=True (--i-understand-real-money)"
                )
            if cfg.bankroll_usd <= 0.0 or cfg.bankroll_usd > MAX_GATE2_BANKROLL_USD:
                raise ValueError(
                    f"Gate 2 bankroll_usd must be in (0, {MAX_GATE2_BANKROLL_USD}], got {cfg.bankroll_usd}"
                )
        elif cfg.env != "demo":
            raise ValueError(f"unsupported env {cfg.env!r}; expected 'demo' or 'prod'")

        self.cfg = cfg
        self.base_url = PROD if cfg.env == "prod" else DEMO
        self.risk = LiveRiskGuard(
            cfg.db_path,
            initial_bankroll_usd=cfg.bankroll_usd,
            max_drawdown=cfg.max_drawdown,
            daily_loss_limit=cfg.daily_loss_limit,
            max_consecutive_drift=cfg.max_consecutive_drift,
        )

        if sync_client is not None:
            self.client = sync_client
        else:
            kd = Path(cfg.key_dir).expanduser()
            key_id = (kd / "key_id").read_text(encoding="utf-8").strip()
            pem = (kd / "private_key.pem").read_bytes()
            self.client = KalshiClient(self.base_url, key_id=key_id, private_key_pem=pem)

        if executor is not None:
            self.executor = executor
        else:
            kd = Path(cfg.key_dir).expanduser()
            key_id = (kd / "key_id").read_text(encoding="utf-8").strip()
            pem = (kd / "private_key.pem").read_bytes()
            self.executor = AsyncKalshiExecutor(
                self.base_url,
                key_id=key_id,
                private_key_pem=pem,
                subaccount=cfg.subaccount,
            )

        if cfg.subaccount is not None:
            self.client.subaccount = cfg.subaccount
            self.executor.subaccount = cfg.subaccount

        # Ensure client/executor match configured env (fail closed!)
        if cfg.env == "demo" and ("demo" not in self.client.base_url or "demo" not in self.executor.base_url):
            raise ValueError("env='demo' cannot use a non-DEMO client or executor")
        if cfg.env == "prod" and ("demo" in self.client.base_url or "demo" in self.executor.base_url):
            raise ValueError("env='prod' cannot use a DEMO client or executor")

        self.shard_order_groups: dict[int, str] = {}
        self._halted_triggered_wipe = False

    async def init_shard_order_groups(
        self, open_groups: dict[int, str] | None = None, stopping: Callable[[], bool] = lambda: False
    ) -> dict[int, str]:
        """Provision isolated 15-second rolling order groups for shard 0 and shard 2, adding to `open_groups`."""
        targets: list[tuple[int, int]] = []
        if self.cfg.enable_lip or self.cfg.enable_weather:
            targets.append((0, self.cfg.shard0_group_contracts_limit))
        if self.cfg.enable_crypto:
            targets.append((2, self.cfg.shard2_group_contracts_limit))
        self.shard_order_groups = {} if open_groups is None else open_groups
        for ex_idx, limit in targets:
            if ex_idx in self.shard_order_groups or stopping():
                continue
            try:
                resp = await self.executor.create_order_group(
                    limit,
                    exchange_index=ex_idx if ex_idx != 0 else None,
                )
                gid = resp.get("order_group_id") or resp.get("id")
                if not gid:
                    raise RuntimeError(f"Kalshi opened an order group on shard {ex_idx} but sent no id")
                self.shard_order_groups[ex_idx] = str(gid)
            except Exception as exc:
                problem = {"exchange_index": ex_idx, "error": repr(exc)[:300]}
                print(json.dumps({"sbe_live_order_group_error": problem}), flush=True)
                # Shard 2 may not be funded or enabled yet on sandbox
                if ex_idx == 0:
                    raise
        return self.shard_order_groups

    async def emergency_wipe_own_groups(self, reason: str) -> None:
        """Delete all owned shard order groups (never calls account-wide cancel_all)."""
        self.risk.halt(reason)
        for ex_idx, gid in list(self.shard_order_groups.items()):
            with contextlib.suppress(Exception):
                await self.executor.delete_order_group(gid, ignore_not_found=True)
            self.shard_order_groups.pop(ex_idx, None)
        self._halted_triggered_wipe = True

    def check_fee_guard_series(self) -> tuple[str, ...]:
        return tuple(self.cfg.watched_zero_fee_series)

    async def check_risk_and_halt_if_needed(
        self,
        *,
        shard0_cash_usd: float,
        shard2_cash_usd: float,
        positions_marked_usd: float,
        reconcile_drift: int = 0,
        now_ts: float | None = None,
    ) -> str | None:
        """Evaluate Gate 2 drawdown, daily-loss, and consecutive-drift circuit breakers."""
        reason = self.risk.evaluate_equity(
            shard0_cash_usd=shard0_cash_usd,
            shard2_cash_usd=shard2_cash_usd,
            positions_marked_usd=positions_marked_usd,
            now_ts=now_ts,
        )
        if not reason:
            reason = self.risk.record_reconcile_drift(reconcile_drift, ts=now_ts)
        if reason and not self._halted_triggered_wipe:
            await self.emergency_wipe_own_groups(reason)
        return reason

    def engines_enabled(self) -> dict[str, bool]:
        return {
            "weather": self.cfg.enable_weather,
            "lip": self.cfg.enable_lip,
            "crypto": self.cfg.enable_crypto,
            "rfq": self.cfg.enable_rfq,
        }

    async def run_preflight(self) -> dict[str, Any]:
        """Run a non-trading preflight check: risk state, fee guard, balances, shard groups."""
        violations = await self.executor.check_maker_fee_guard(self.check_fee_guard_series())
        bal = await asyncio.to_thread(self.client.balance)
        shards: dict[int, float] = {}
        for row in bal.get("balance_breakdown") or []:
            shards[int(row.get("exchange_index") or 0)] = dollars(row.get("balance"))
        if not shards:
            shards[0] = dollars(bal.get("balance_dollars") or (float(bal.get("balance") or 0) / 100.0))
        return {
            "env": self.cfg.env,
            "subaccount": self.cfg.subaccount,
            "halted_reason": self.risk.halted_reason,
            "fee_guard_ok": len(violations) == 0,
            "fee_violations": [v.series_ticker for v in violations],
            "shard_balances": shards,
            "engines_enabled": self.engines_enabled(),
            "hard_limits": {
                "bankroll_usd": self.cfg.bankroll_usd,
                "max_drawdown": self.cfg.max_drawdown,
                "daily_loss_limit": self.cfg.daily_loss_limit,
                "max_consecutive_drift": self.cfg.max_consecutive_drift,
            },
        }

    async def aclose(self) -> None:
        for ex_idx, gid in list(self.shard_order_groups.items()):
            with contextlib.suppress(Exception):
                await self.executor.delete_order_group(gid, ignore_not_found=True)
            self.shard_order_groups.pop(ex_idx, None)
        await self.executor.aclose()
        self.client.close()
        self.risk.close()

    def build_execution_runner(self, *, trades_after_resume: bool = True) -> SBEDemoGateRunner:
        """Build the underlying multi-engine SBE runner bound to `LiveRiskGuard` and `sbel-` prefix."""
        dcfg = DemoGateConfig(
            db_path=self.cfg.db_path,
            key_dir=self.cfg.key_dir,
            bankroll_usd=round(self.cfg.bankroll_usd * self.cfg.capital_fraction, 2),
            min_free_cash_usd=self.cfg.min_free_cash_usd,
            max_quote_usd=self.cfg.max_quote_usd,
            max_lp_quotes=self.cfg.max_lp_quotes,
            max_closing_offers=self.cfg.max_closing_offers,
            contracts_per_side=self.cfg.contracts_per_side,
            min_contracts=self.cfg.min_contracts,
            prefer_no_side=self.cfg.prefer_no_side,
            lp_no_only=self.cfg.lp_no_only,
            lp_max_markets_per_family=self.cfg.lp_max_markets_per_family,
            lp_exclude_families=self.cfg.lp_exclude_families,
            yes_yield_multiplier=self.cfg.yes_yield_multiplier,
            max_volume_24h=self.cfg.max_volume_24h,
            max_day_move=self.cfg.max_day_move,
            min_entry_quiet_s=self.cfg.min_entry_quiet_s,
            order_group_contracts_limit=self.cfg.shard0_group_contracts_limit,
            crypto_assets=self.cfg.crypto_assets,
            crypto_min_rvol=self.cfg.crypto_min_rvol,
            crypto_pin_max_tau_s=self.cfg.crypto_pin_max_tau_s,
            crypto_pin_max_abs_z=self.cfg.crypto_pin_max_abs_z,
            crypto_max_monotone_viol=self.cfg.crypto_max_monotone_viol,
            crypto_max_quotes=self.cfg.crypto_max_quotes,
            weather_series=self.cfg.weather_series,
            weather_max_remaining_hours=self.cfg.weather_max_remaining_hours,
            weather_open_max_remaining_hours=self.cfg.weather_open_max_remaining_hours,
            weather_min_ev=self.cfg.weather_min_ev,
            weather_min_bid=self.cfg.weather_min_bid,
            weather_max_bid=self.cfg.weather_max_bid,
            weather_max_quotes=self.cfg.weather_max_quotes,
            weather_max_quotes_per_event=self.cfg.weather_max_quotes_per_event,
            weather_cli_rounding_buffer_f=self.cfg.weather_cli_rounding_buffer_f,
            weather_max_market_disagreement=self.cfg.weather_max_market_disagreement,
            weather_max_ladder_disagreement=self.cfg.weather_max_ladder_disagreement,
            duration_s=self.cfg.duration_s,
            client_prefix=SBE_LIVE_CLIENT_PREFIX,
            shares_account=self.cfg.env == "demo" and self.cfg.subaccount is None,
            enable_lip=self.cfg.enable_lip,
            enable_crypto=self.cfg.enable_crypto,
            enable_weather=self.cfg.enable_weather,
            enable_rfq=self.cfg.enable_rfq,
            watched_zero_fee_series=self.cfg.watched_zero_fee_series,
        )
        return SBEDemoGateRunner(
            dcfg,
            sync_client=self.client,
            executor=self.executor,
            allow_prod=(self.cfg.env == "prod"),
            risk_guard=self.risk,
            shard_order_groups=self.shard_order_groups,
            open_missing_order_groups=self.init_shard_order_groups if trades_after_resume else None,
            needs_group_per_shard=True,
        )

    async def _run_halted_monitor(self, halted_reason: str) -> dict[str, Any]:
        inner = self.build_execution_runner(trades_after_resume=False)
        inner._halt_shutdown_done = True
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        loop.set_default_executor(_DaemonThreadExecutor())
        installed_sigs: list[signal.Signals] = []

        def _request_stop() -> None:
            stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _request_stop)
                installed_sigs.append(sig)
            except (NotImplementedError, RuntimeError):
                pass

        async def _timer() -> None:
            if self.cfg.duration_s is not None:
                await asyncio.sleep(self.cfg.duration_s)
                stop_event.set()

        timer_task = asyncio.create_task(_timer()) if self.cfg.duration_s is not None else None

        async def _check() -> None:
            try:
                await inner._reconcile_once()
            except Exception as exc:
                inner.store.log_event("reconcile_error", repr(exc))
                inner.store.commit()

        check = asyncio.create_task(_check())
        stop_asked = asyncio.create_task(stop_event.wait())
        try:
            while True:
                await asyncio.wait([check, stop_asked], return_when=asyncio.FIRST_COMPLETED)
                if stop_event.is_set():
                    break
                still_halted = self.risk.halted_reason
                hb = {
                    "env": self.cfg.env,
                    "halted_reason": still_halted,
                    "restart_to_trade": not still_halted,
                    "peak_equity_usd": self.risk.peak_equity_usd,
                    "started": False,
                    "last_drift": inner.last_drift,
                    "position_diff_markets": inner._position_difference[0],
                    "position_diff_contracts": inner._position_difference[1],
                    "exchange_portfolio_value_usd": inner._exchange_portfolio_value_usd,
                }
                print(json.dumps({"sbe_live_halted_heartbeat": hb}), flush=True)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=inner.cfg.reconcile_s)
                if stop_event.is_set():
                    break
                check = asyncio.create_task(_check())
            inner._track_orders_the_ledger_lists()
            await inner._cancel_then_end_tasks([check])
            final_reason = self.risk.halted_reason or halted_reason
            final_peak = self.risk.peak_equity_usd
            return {
                "env": self.cfg.env,
                "halted_reason": final_reason,
                "peak_equity_usd": final_peak,
                "started": False,
            }
        finally:
            started = [task for task in (check, stop_asked, timer_task) if task is not None]
            for task in started:
                task.cancel()
            await asyncio.gather(*started, return_exceptions=True)
            for sig in installed_sigs:
                with contextlib.suppress(Exception):
                    loop.remove_signal_handler(sig)
            inner.store.close()
            await self.aclose()

    async def run(self) -> dict[str, Any]:
        """Run the full Gate 2 multi-engine SBE execution loop with durable risk circuit breakers."""
        halted = self.risk.halted_reason
        start = {"env": self.cfg.env, "engines_enabled": self.engines_enabled(), "halted_reason": halted}
        print(json.dumps({"sbe_live_start": start}), flush=True)
        self.risk.record_start(halted=bool(halted))
        if halted:
            return await self._run_halted_monitor(halted)
        inner = self.build_execution_runner()
        try:
            hb = await inner.run()
            hb["env"] = self.cfg.env
            hb["halted_reason"] = self.risk.halted_reason
            hb["peak_equity_usd"] = self.risk.peak_equity_usd
            return hb
        finally:
            self.risk.close()


def sbe_live_status(db_path: str | Path = DEFAULT_LIVE_DB) -> dict[str, Any]:
    path = Path(db_path)
    if not path.exists():
        return {"available": False, "note": f"sbe live db not found at {path}"}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        state_rows = con.execute("SELECT key, value, updated_ts FROM sbe_live_state").fetchall()
        state = {r["key"]: json.loads(r["value"]) for r in state_rows}
        eq = con.execute("SELECT * FROM sbe_live_equity ORDER BY ts DESC LIMIT 1").fetchone()
        return {
            "available": True,
            "halted_reason": state.get("halted_reason"),
            "peak_equity_usd": state.get("peak_equity_usd"),
            "day_start_equity_usd": state.get("day_start_equity_usd"),
            "consecutive_drift": state.get("consecutive_drift", 0),
            "latest_equity": dict(eq) if eq else None,
        }
    finally:
        con.close()
