"""Gather the state of the bots for a scheduled check-in. Prints JSON; changes nothing except
its own bookmark of when it last ran (data/checkin_state.json).

Usage: python scripts/checkin.py            # paper, demo and the twin, on the machine that runs them
       python scripts/checkin.py live       # the live bot, on its server
"""

import json
import subprocess
import sys
import time
from pathlib import Path

from pmbot import config
from pmbot.ledger.db import Ledger
from pmbot.score import lp_report, report

BOTS = {
    "paper": {"config": "config/settings.yaml", "log": "logs/bot.log", "process": "pmbot cycle --every 600", "interval_s": 600},
    "demo": {"config": "config/demo.yaml", "log": "logs/demo.log", "process": "pmbot cycle --every 300", "interval_s": 300},
    "twin": {"config": "config/twin.yaml", "log": "logs/twin.log", "process": "pmbot cycle --every 240", "interval_s": 240},
    "live": {"config": "config/live.yaml", "log": "logs/live.log", "process": "pmbot cycle --every 300", "interval_s": 300},
}
STATE = Path("data/checkin_state.json")


def running(pattern: str) -> bool:
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0


def cycle_gaps(ledger: Ledger, mode: str, since: int, now: int) -> list[int]:
    """Seconds between consecutive cycles since `since`, using equity_history's (mode, ts) primary key
    rather than scanning the unindexed `ts` column of the multi-GB snapshots table."""
    rows = ledger.query("SELECT ts FROM equity_history WHERE mode=? AND ts>? ORDER BY ts", [mode, since])
    stamps = [since] + [r["ts"] for r in rows] + [now]
    return [b - a for a, b in zip(stamps, stamps[1:])]


def last_cycle_ts(ledger: Ledger, mode: str) -> int:
    last = ledger.get_state(f"lp_last_step:{mode}") or 0
    if ledger.get_state(f"halted:{mode}"):
        last = max(last, ledger.one("SELECT MAX(ts) AS ts FROM equity_history WHERE mode=?", [mode])["ts"] or 0)
    return last


def main(wanted: list[str] | None = None) -> None:
    wanted = wanted or sys.argv[1:] or ["paper", "demo", "twin"]
    now = int(time.time())
    since = json.loads(STATE.read_text())["ts"] if STATE.exists() else now - 6 * 3600
    out = {"checked_at": time.strftime("%Y-%m-%d %H:%M %Z"), "hours_since_last_checkin": round((now - since) / 3600, 1), "bots": {}}
    for name in wanted:
        bot = BOTS[name]
        cfg = config.load(bot["config"])
        ledger = Ledger(cfg.ledger_path)
        mode = cfg.mode
        last_cycle = last_cycle_ts(ledger, mode)
        log = Path(bot["log"]).read_text().splitlines() if Path(bot["log"]).exists() else []
        q = lambda sql, *a: ledger.one(sql, a)["n"]
        gaps = cycle_gaps(ledger, mode, since, now)
        info = {
            "mode": mode,
            "longest_gap_between_cycles_min": round(max(gaps) / 60, 1) if gaps else None,
            "gaps_over_30_min": sum(g > 1800 for g in gaps),
            "process_running": running(bot["process"]),
            "minutes_since_last_cycle": round((now - last_cycle) / 60, 1) if last_cycle else None,
            # A cycle with forecasts can take ~10 minutes on top of the interval.
            "stuck": bool(last_cycle) and now - last_cycle > bot["interval_s"] + 1800,
            "halted": ledger.get_state(f"halted:{mode}"),
            "cycles_logged_total": sum("cycle:" in line for line in log),
            "cycle_failures_total": sum("cycle failed" in line for line in log),
            "last_failure_line": next((line[:300] for line in reversed(log) if "cycle failed" in line), None),
            "since_last_checkin": {
                "orders_placed": q("SELECT COUNT(*) AS n FROM orders WHERE mode=? AND created_ts>?", mode, since),
                "orders_cancelled": q("SELECT COUNT(*) AS n FROM orders WHERE mode=? AND status='cancelled' AND updated_ts>?", mode, since),
                "fills": q("SELECT COUNT(*) AS n FROM fills f JOIN orders o ON o.client_order_id=f.client_order_id WHERE o.mode=? AND f.ts>?", mode, since),
                "markets_settled": q("SELECT COUNT(*) AS n FROM markets WHERE result IN ('yes','no','scalar') AND updated_ts>?", since),
                "risk_event_counts": {r["kind"]: r["n"] for r in ledger.query(
                    "SELECT kind, COUNT(*) AS n FROM risk_events WHERE ts>? GROUP BY kind ORDER BY n DESC", [since])},
                "risk_events": [dict(r) for r in ledger.query(
                    "SELECT datetime(ts,'unixepoch','localtime') AS at, kind, substr(detail,1,200) AS detail FROM risk_events WHERE ts>? ORDER BY id DESC LIMIT 8", [since])],
            },
            "resting_orders": q("SELECT COUNT(*) AS n FROM orders WHERE mode=? AND status IN ('resting','partial')", mode),
            "orders_in_last_hour": q("SELECT COUNT(*) AS n FROM orders WHERE mode=? AND created_ts>?", mode, now - 3600),
            "hourly_order_cap": cfg.risk.max_orders_per_hour,
        }
        if mode == "shadow":
            info["reward_strategy"] = lp_report(ledger, mode)
        if name == "paper":
            score = report(ledger, mode)
            info["forecasts"] = {k: score.get(k) for k in ("resolved_events", "target_events", "forecast_runs", "brier",
                                                            "confirmation_half", "simulated_pnl", "price_correction_baseline", "gate0")}
        if mode != "shadow":
            info["self_check_last"] = ledger.get_state(f"last_consistency:{mode}")
            info["self_check_bad_streak"] = ledger.get_state(f"inconsistent_streak:{mode}") or 0
            try:
                from pmbot.consistency import check
                from pmbot.runner import trading_client
                client = trading_client(cfg)
                live = check(ledger, client, mode)
                info["exchange_check_now"] = {"ok": live.ok, "summary": live.summary()}
                info["exchange_balance"] = client.balance().get("balance_dollars")
                # Cash the ledger's fills and settlements do not explain. With no deposits or withdrawals,
                # that is what the exchange has credited (liquidity rewards) since the bot first started.
                from pmbot.portfolio import account, mark_to_market
                implied_start = float(info["exchange_balance"]) - account(ledger, mode, 0.0).cash
                acct, initial = account(ledger, mode, implied_start), ledger.get_state(f"initial_cash:{mode}")
                info["money"] = {
                    "initial_cash": initial, "cash_now": round(acct.cash, 4), "open_positions": len(acct.open_positions),
                    "positions_cost": round(acct.open_cost, 4), "equity_marked": round(mark_to_market(ledger, acct), 4),
                    "realized_trading_pnl": round(acct.realized, 4),
                    "credited_cash_not_from_trading": round(implied_start - initial, 4) if initial is not None else None,
                }
                info["reward_strategy"] = lp_report(ledger, mode)
            except Exception as e:
                info["exchange_check_now"] = {"ok": None, "error": repr(e)[:300]}
        out["bots"][name] = info

    STATE.write_text(json.dumps({"ts": now}))
    print(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    main()
