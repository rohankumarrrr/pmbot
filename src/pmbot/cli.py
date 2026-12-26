from __future__ import annotations

import argparse
import json
import time

from . import catalog, config
from .kalshi.client import DEMO, PROD, KalshiClient
from .ledger.db import Ledger
from .portfolio import account, mark_to_market
from .universe import candidates


def cmd_cycle(args, cfg) -> None:
    from .runner import Runner, log
    runner = Runner(cfg)
    while True:
        started = time.time()
        try:
            log("cycle:", json.dumps(runner.cycle(forecast=not args.no_forecast), default=str))
        except Exception as e:
            # Keep the loop alive; a run of failures is visible in the log and risk_events.
            log("cycle failed:", repr(e)[:300])
            runner.ledger.risk_event("cycle_error", repr(e)[:500])
            if not args.every:
                raise
        if not args.every:
            return
        time.sleep(max(5, args.every - (time.time() - started)))


def cmd_universe(args, cfg) -> None:
    ledger, client = Ledger(cfg.ledger_path), KalshiClient(DEMO if cfg.mode == "demo" else PROD)
    quotes = catalog.pull_open_quotes(client, ledger)
    cands = candidates(quotes, cfg.universe)
    print(f"{len(quotes)} open markets -> {len(cands)} candidate events ({sum(c.tradable for c in cands)} tradable)")
    for c in cands[: args.limit]:
        q = c.quotes[0]
        print(f"{c.event_ticker:36s} {c.category[:12]:12s} {'T' if c.tradable else 's'} age {c.listing_age_days:5.1f}d "
              f"closes {c.days_to_close:5.1f}d {len(c.quotes)}m {q.yes_bid:.2f}/{q.yes_ask:.2f} {q.title[:60]}")


def cmd_score(args, cfg) -> None:
    from .score import report
    print(json.dumps(report(Ledger(cfg.ledger_path), cfg.mode), indent=2, default=str))


def cmd_lp(args, cfg) -> None:
    from .score import lp_report
    print(json.dumps(lp_report(Ledger(cfg.ledger_path), cfg.mode), indent=2))


def start_balance(cfg) -> float:
    """Shadow uses the configured bankroll; demo and live start from what the ledger has spent plus
    what the exchange holds now, so cash reported here matches the exchange."""
    if cfg.mode == "shadow":
        return float(cfg.bankroll_usd)
    from .runner import trading_client
    ledger = Ledger(cfg.ledger_path)
    spent = account(ledger, cfg.mode, 0.0)
    return float(trading_client(cfg).balance()["balance_dollars"]) - spent.cash


def cmd_status(args, cfg) -> None:
    ledger = Ledger(cfg.ledger_path)
    acct = account(ledger, cfg.mode, start_balance(cfg))
    resting = ledger.one("SELECT COUNT(*) AS n FROM orders WHERE mode=? AND status IN ('resting','partial')", [cfg.mode])["n"]
    print(json.dumps({
        "mode": cfg.mode, "halted": ledger.get_state(f"halted:{cfg.mode}"),
        "cash": round(acct.cash, 2), "open_positions": len(acct.open_positions), "open_cost": round(acct.open_cost, 2),
        "realized_pnl": round(acct.realized, 2), "equity_marked": round(mark_to_market(ledger, acct), 2),
        "resting_orders": resting,
        "recent_risk_events": [dict(r) for r in ledger.query("SELECT ts, kind, detail FROM risk_events ORDER BY id DESC LIMIT 5")],
    }, indent=2))


def cmd_dashboard(args, cfg) -> None:
    from .dashboard import write
    print(write(Ledger(cfg.ledger_path), cfg, args.out))


def cmd_halt(args, cfg) -> None:
    if cfg.mode == "shadow":
        from .runner import Runner
        runner = Runner(cfg)
        runner.risk.halt(args.reason)
        runner.broker.cancel_all(args.reason)
    else:
        from .halt import halt_exchange
        failed = halt_exchange(cfg, args.reason)
        if failed:
            lease = cfg.risk.get("order_lease_minutes", 0)
            raise SystemExit("HALT NOT CONFIRMED:\n" + "".join(f"  - {f}\n" for f in failed)
                             + "Run `pmbot halt` again, or cancel the orders on the exchange's website."
                             + (f" If the bot is stopped, its orders lapse within {lease} minutes." if lease else ""))
    print("halted; all resting orders cancelled")


def cmd_resume(args, cfg) -> None:
    from .risk import RiskManager
    ledger = Ledger(cfg.ledger_path)
    RiskManager(ledger, cfg, cfg.mode, float(cfg.bankroll_usd)).resume()
    if cfg.mode != "shadow":
        # The kill switch also tripped the exchange-side order group; without a reset every new order is refused.
        from .runner import trading_client
        gid = ledger.get_state(f"order_group:{cfg.mode}")
        if gid:
            trading_client(cfg).reset_order_group(gid)
    print("resumed")


def _show_settings(ledger, cfg) -> None:
    from . import overrides
    base = dict(cfg["lp"])
    changed, now_ = overrides.load(ledger, cfg.mode), overrides.effective(base, ledger, cfg.mode)
    print(json.dumps({
        "mode": cfg.mode,
        "changed_at_run_time": {f"lp.{k}": {"config_file": base.get(k), "now": now_.get(k)} for k in sorted(changed)},
        "paused_families": now_.get("exclude_families") or [],
        "hard_limits_not_adjustable_here": {f"lp.{k}": base.get(k) for k in sorted(overrides.LOCKED) if k in base},
        "adjustable": {f"lp.{k}": now_[k] for k in sorted(now_) if k not in overrides.LOCKED},
    }, indent=2))


def cmd_set(args, cfg) -> None:
    from . import overrides
    ledger, base = Ledger(cfg.ledger_path), dict(cfg["lp"])
    try:
        before = overrides.put(ledger, cfg.mode, base, args.setting, overrides.parse(args.value), args.why)
    except ValueError as e:
        raise SystemExit(f"not changed: {e}")
    print(f"{cfg.mode}: {args.setting} was {before!r}, now {overrides.parse(args.value)!r}; takes effect on the next cycle")


def cmd_unset(args, cfg) -> None:
    from . import overrides
    ledger, base = Ledger(cfg.ledger_path), dict(cfg["lp"])
    try:
        had = overrides.drop(ledger, cfg.mode, base, args.setting, args.why)
    except ValueError as e:
        raise SystemExit(f"not changed: {e}")
    print(f"{cfg.mode}: {args.setting} is back to the config file's value" if had else f"{cfg.mode}: {args.setting} was not changed at run time")


def cmd_pause(args, cfg) -> None:
    from . import overrides
    ledger, base = Ledger(cfg.ledger_path), dict(cfg["lp"])
    fn = overrides.unpause if args.cmd == "unpause" else overrides.pause
    families = fn(ledger, cfg.mode, base, args.prefix, args.why)
    print(f"{cfg.mode}: paused families now {families}; takes effect on the next cycle"
          + ("" if args.cmd == "unpause" else " (quotes resting there are pulled)"))


def cmd_settings(args, cfg) -> None:
    _show_settings(Ledger(cfg.ledger_path), cfg)


def cmd_sbe_shadow(args, cfg) -> None:
    import asyncio
    from .sbe_shadow import SBEShadowEngine, ShadowConfig, load_prod_readonly_client

    scfg = ShadowConfig(
        db_path=args.db,
        tape_dir=args.tape_dir,
        key_dir=args.key_dir,
        bankroll_usd=args.bankroll,
        max_quote_usd=args.max_quote,
        record_tape=not args.no_tape,
        duration_s=args.seconds if args.seconds > 0 else None,
    )
    client = load_prod_readonly_client(scfg.key_dir)
    try:
        hb = asyncio.run(SBEShadowEngine(client, scfg).run())
        print(json.dumps(hb, indent=2))
    finally:
        client.close()


def cmd_sbe_status(args, cfg) -> None:
    from .sbe_shadow import sbe_status

    print(json.dumps(sbe_status(args.db), indent=2))


def cmd_sbe_demo(args, cfg) -> None:
    import asyncio
    from .sbe_demo import DemoGateConfig, SBEDemoGateRunner

    dcfg = DemoGateConfig(
        db_path=args.db,
        key_dir=args.key_dir,
        bankroll_usd=args.bankroll,
        max_quote_usd=args.max_quote,
        max_lp_quotes=args.max_lp_quotes,
        shares_account=True,
        duration_s=args.seconds if args.seconds > 0 else None,
    )
    hb = asyncio.run(SBEDemoGateRunner(dcfg).run())
    print(json.dumps(hb, indent=2))


def cmd_sbe_demo_status(args, cfg) -> None:
    from .sbe_demo import sbe_demo_status

    print(json.dumps(sbe_demo_status(args.db), indent=2))


def cmd_sbe_live(args, cfg) -> None:
    import asyncio
    from .sbe_live import LiveSBEConfig, SBELiveRunner

    lcfg = LiveSBEConfig(
        env=args.env,
        confirm_live=args.i_understand_real_money,
        db_path=args.db,
        key_dir=args.key_dir,
        subaccount=args.subaccount,
        bankroll_usd=args.bankroll,
        max_quote_usd=args.max_quote if args.max_quote > 0 else None,
        enable_lip=not args.no_lip,
        enable_crypto=args.crypto and not args.no_crypto,
        enable_weather=not args.no_weather,
        duration_s=args.seconds if args.seconds > 0 else None,
    )
    hb = asyncio.run(SBELiveRunner(lcfg).run())
    print(json.dumps(hb, indent=2))


def cmd_sbe_live_preflight(args, cfg) -> None:
    import asyncio
    from .sbe_live import LiveSBEConfig, SBELiveRunner

    lcfg = LiveSBEConfig(
        env=args.env,
        confirm_live=args.i_understand_real_money,
        db_path=args.db,
        key_dir=args.key_dir,
        subaccount=args.subaccount,
        bankroll_usd=args.bankroll,
        enable_crypto=args.crypto and not args.no_crypto,
    )

    async def _run() -> dict:
        runner = SBELiveRunner(lcfg)
        try:
            return await runner.run_preflight()
        finally:
            await runner.aclose()

    print(json.dumps(asyncio.run(_run()), indent=2))


def cmd_sbe_live_status(args, cfg) -> None:
    from .sbe_live import sbe_live_status

    print(json.dumps(sbe_live_status(args.db), indent=2))


def cmd_sbe_live_resume(args, cfg) -> None:
    from .sbe_live import LiveRiskGuard

    guard = LiveRiskGuard(args.db, initial_bankroll_usd=args.bankroll)
    try:
        was_halted_by = guard.halted_reason
        guard.resume(why=args.why or "cli_resume")
        restart = guard.restart_to_trade
        next_step = ("Restart sbe-live: it was started while halted and places nothing until then." if restart else
                     "Nothing to do if sbe-live is running: it opens new order groups at its next check, then trades.")
        next_step += (" A resume keeps the peak and the day's starting equity: if equity is still below the drawdown "
                      "or daily-loss floor, the next check halts it again.")
        print(json.dumps({**guard.status(), "was_halted_by": was_halted_by, "restart_to_trade": restart,
                          "next_step": next_step}, indent=2))
    finally:
        guard.close()


def cmd_dashboard_server(args, cfg) -> None:
    from .web.server import run_server

    run_server(
        host=args.host,
        port=args.port,
        root_dir=args.root,
        sbe_db=args.sbe_db,
        tape_dir=args.tape_dir,
        logs_dir=args.logs_dir,
        fast_interval_s=args.fast_interval,
        full_interval_s=args.full_interval,
        allow_ssh=not args.no_ssh,
    )


def main() -> None:
    ap = argparse.ArgumentParser(prog="pmbot")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("cycle", help="run one cycle, or loop with --every")
    c.add_argument("--no-forecast", action="store_true", help="catalog, fills and settlements only; no model calls")
    c.add_argument("--every", type=int, default=0, help="seconds between cycles; 0 runs once")
    c.set_defaults(fn=cmd_cycle)
    u = sub.add_parser("universe", help="list candidate events")
    u.add_argument("--limit", type=int, default=40)
    u.set_defaults(fn=cmd_universe)
    sub.add_parser("score", help="score resolved forecasts and check gate 0").set_defaults(fn=cmd_score)
    sub.add_parser("lp", help="liquidity-reward strategy: estimated rewards vs fill costs").set_defaults(fn=cmd_lp)
    sub.add_parser("status", help="account, orders and risk state").set_defaults(fn=cmd_status)
    d = sub.add_parser("dashboard", help="write a one-page HTML view of the account")
    d.add_argument("--out", default="data/dashboard.html")
    d.set_defaults(fn=cmd_dashboard)
    h = sub.add_parser("halt", help="kill switch: stop trading and cancel everything")
    h.add_argument("reason", nargs="?", default="manual")
    h.set_defaults(fn=cmd_halt)
    sub.add_parser("resume", help="clear a halt").set_defaults(fn=cmd_resume)
    st = sub.add_parser("set", help="change a reward-strategy setting while the bot runs (next cycle, no restart)")
    st.add_argument("setting", help="for example lp.max_markets_per_family")
    st.add_argument("value", help="for example 2, 0.35, true or '[[0.15, -0.45], [0.50, -0.35]]'")
    st.add_argument("--why", default="", help="reason, written to the risk-event log")
    st.set_defaults(fn=cmd_set)
    us = sub.add_parser("unset", help="go back to the config file's value for a setting")
    us.add_argument("setting")
    us.add_argument("--why", default="")
    us.set_defaults(fn=cmd_unset)
    for name, text in (("pause", "stop quoting every market whose ticker starts with PREFIX and pull its quotes"),
                       ("unpause", "quote that family again")):
        pz = sub.add_parser(name, help=text)
        pz.add_argument("prefix", help="for example KXAAAGAS")
        pz.add_argument("--why", default="")
        pz.set_defaults(fn=cmd_pause)
    sub.add_parser("settings", help="reward-strategy settings in force, and what was changed at run time").set_defaults(fn=cmd_settings)
    sh = sub.add_parser("sbe-shadow", help="run the 24/7 SBE multi-engine production shadow lab & tape recorder")
    sh.add_argument("--db", default="data/sbe_shadow.sqlite")
    sh.add_argument("--tape-dir", default="data/tape")
    sh.add_argument("--key-dir", default="~/.config/pmbot/prod_readonly")
    sh.add_argument("--bankroll", type=float, default=500.0)
    sh.add_argument("--max-quote", type=float, default=50.0)
    sh.add_argument("--seconds", type=float, default=0.0, help="run for N seconds then exit; 0 = forever")
    sh.add_argument("--no-tape", action="store_true")
    sh.set_defaults(fn=cmd_sbe_shadow)
    ss = sub.add_parser("sbe-status", help="summarize the SBE multi-engine shadow database")
    ss.add_argument("--db", default="data/sbe_shadow.sqlite")
    ss.set_defaults(fn=cmd_sbe_status)
    sd = sub.add_parser("sbe-demo", help="run the SBE Demo Execution Gate (Kalshi DEMO fake money only)")
    sd.add_argument("--db", default="data/sbe_demo.sqlite")
    sd.add_argument("--key-dir", default="~/.config/pmbot/demo")
    sd.add_argument("--bankroll", type=float, default=60.0)
    sd.add_argument("--max-quote", type=float, default=4.0)
    sd.add_argument("--max-lp-quotes", type=int, default=8)
    sd.add_argument("--seconds", type=float, default=0.0, help="run for N seconds then cleanly cancel own orders; 0 = forever")
    sd.set_defaults(fn=cmd_sbe_demo)
    sds = sub.add_parser("sbe-demo-status", help="summarize the SBE Demo Execution Gate database")
    sds.add_argument("--db", default="data/sbe_demo.sqlite")
    sds.set_defaults(fn=cmd_sbe_demo_status)
    sl = sub.add_parser("sbe-live", help="run the Gate 2 SBE multi-engine live runner (requires --i-understand-real-money for prod)")
    sl.add_argument("--env", choices=["demo", "prod"], default="demo")
    sl.add_argument("--i-understand-real-money", action="store_true")
    sl.add_argument("--db", default="data/sbe_live.sqlite")
    sl.add_argument("--key-dir", default="~/.config/pmbot/demo")
    sl.add_argument("--subaccount", type=int, default=None, help="explicit Kalshi subaccount number (e.g. 2)")
    sl.add_argument("--bankroll", type=float, default=500.0)
    sl.add_argument("--max-quote", type=float, default=0.0, help="per-quote USD cap (0 = auto 6%% of bankroll, max $25)")
    sl.add_argument("--no-lip", action="store_true")
    sl.add_argument("--crypto", action="store_true",
                    help="quote crypto, which is off by default; not on prod until a crypto order has been placed and "
                         "tracked correctly on demo, and then only by the owner's decision (docs/DESIGN.md)")
    sl.add_argument("--no-crypto", action="store_true", help="keep crypto off, even if --crypto is given")
    sl.add_argument("--no-weather", action="store_true")
    sl.add_argument("--seconds", type=float, default=0.0, help="run for N seconds then cleanly cancel own orders; 0 = forever")
    sl.set_defaults(fn=cmd_sbe_live)
    slp = sub.add_parser("sbe-live-preflight", help="run non-trading Gate 2 preflight check (risk state, fee guard, shard balances)")
    slp.add_argument("--env", choices=["demo", "prod"], default="demo")
    slp.add_argument("--i-understand-real-money", action="store_true")
    slp.add_argument("--db", default="data/sbe_live.sqlite")
    slp.add_argument("--key-dir", default="~/.config/pmbot/demo")
    slp.add_argument("--subaccount", type=int, default=None, help="explicit Kalshi subaccount number (e.g. 2)")
    slp.add_argument("--bankroll", type=float, default=500.0)
    slp.add_argument("--crypto", action="store_true", help="check a run that is given --crypto")
    slp.add_argument("--no-crypto", action="store_true", help="check a run with crypto off, even if --crypto is given")
    slp.set_defaults(fn=cmd_sbe_live_preflight)
    sls = sub.add_parser("sbe-live-status", help="summarize the SBE Live risk guard & equity database")
    sls.add_argument("--db", default="data/sbe_live.sqlite")
    sls.set_defaults(fn=cmd_sbe_live_status)
    slr = sub.add_parser("sbe-live-resume", help="explicitly clear a durable SBE Live risk halt, and say whether the bot needs a restart")
    slr.add_argument("--db", default="data/sbe_live.sqlite")
    slr.add_argument("--bankroll", type=float, default=500.0)
    slr.add_argument("--why", default="operator_resume")
    slr.set_defaults(fn=cmd_sbe_live_resume)
    ds = sub.add_parser("dashboard-server", help="run the live read-only TradingView web dashboard")
    ds.add_argument("--host", default="127.0.0.1")
    ds.add_argument("--port", type=int, default=8787)
    ds.add_argument("--root", default=".")
    ds.add_argument("--sbe-db", default=None)
    ds.add_argument("--tape-dir", default=None)
    ds.add_argument("--logs-dir", default=None)
    ds.add_argument("--fast-interval", type=float, default=2.0)
    ds.add_argument("--full-interval", type=float, default=15.0)
    ds.add_argument("--no-ssh", action="store_true")
    ds.set_defaults(fn=cmd_dashboard_server)
    args = ap.parse_args()
    args.fn(args, config.load(args.config))


if __name__ == "__main__":
    main()
