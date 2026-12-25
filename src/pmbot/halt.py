from __future__ import annotations

import contextlib
import signal
import threading
from pathlib import Path
from time import monotonic, sleep
from typing import Callable

import httpx

from .execution.brokers import KalshiBroker
from .ledger.db import Ledger, now
from .risk import RiskManager
from .runner import log, trading_client

GIVE_UP_S = 300
CANCEL_ALL_SPACING_S = 61       # Kalshi takes one account-wide cancel-all a minute since 2026-12-24
LEDGER_BUSY_MS = 5000
GROUP_POLL_S = 0.5
LONGEST_SEND_S = 90
NO_GROUP = "none: the bot has placed no order yet"


class NoUseRetrying(Exception):
    pass


def say(text: str) -> None:
    with contextlib.suppress(OSError, ValueError):
        log(text)


@contextlib.contextmanager
def signals_handled_by(handler, *signals):
    before = {s: signal.signal(s, handler) for s in signals}
    try:
        yield
    finally:
        for s, old in before.items():
            signal.signal(s, old)


class Step(threading.Thread):
    def __init__(self, name: str, unless_done: str, fn: Callable[[], str], until: float,
                 longest_wait: float = 15, wait_429: float = 0):
        super().__init__(name=name, daemon=True)
        self.unless_done, self.fn, self.until = unless_done, fn, until
        self.longest_wait, self.wait_429 = longest_wait, wait_429
        self.done, self.error = False, "not finished"
        self.start()

    def run(self) -> None:
        wait = 1.0
        while True:
            try:
                result = self.fn()
            except (NoUseRetrying, SystemExit) as e:
                self.error = str(e)
                return say(f"{self.name}: FAILED, giving up: {self.error}")
            except Exception as e:
                self.error = repr(e)[:200]
                pause = max(wait, self.wait_429 if getattr(e, "status", None) == 429 else 0)
                if monotonic() + pause > self.until:
                    return say(f"{self.name}: FAILED, giving up: {self.error}")
                say(f"{self.name}: FAILED, trying again in {pause:.0f} s: {self.error}")
                sleep(pause)
                wait = min(wait * 2, self.longest_wait)
            else:
                self.done = True
                return say(f"{self.name}: {result}")


def halt_exchange(cfg, reason: str) -> list[str]:
    until, mode, subaccount = monotonic() + GIVE_UP_S, cfg.mode, cfg.kalshi.subaccount

    def ledger() -> Ledger:
        path = Path(cfg.ledger_path).absolute()
        if not path.is_file():
            raise NoUseRetrying(f"no ledger at {path}, run this from the bot's folder")
        led = Ledger(path)
        led.db.execute(f"PRAGMA busy_timeout = {LEDGER_BUSY_MS}")
        return led

    def one_attempt_client():
        return trading_client(cfg, max_retries=1, timeout=httpx.Timeout(30, connect=10))

    def set_flag() -> str:
        RiskManager(ledger(), cfg, mode, 0.0).halt(reason)
        return "set, a running bot places nothing new"

    def cancel_all() -> str:
        one_attempt_client().cancel_all(subaccount)
        return "confirmed by the exchange"

    def first_order_may_be_on_its_way(led: Ledger) -> bool:
        return flag.is_alive() or cancel.is_alive() or led.one(
            "SELECT 1 FROM orders WHERE mode=? AND status='submitting' AND created_ts>?", [mode, now() - LONGEST_SEND_S]) is not None

    def trigger_group() -> str:
        led, client = ledger(), one_attempt_client()
        while True:
            look_again = first_order_may_be_on_its_way(led)
            gid = led.get_state(f"order_group:{mode}")
            if gid:
                client.trigger_order_group(gid)
                return "triggered, the bot's orders are cancelled and new ones refused until `pmbot resume`"
            if not look_again:
                return NO_GROUP
            sleep(GROUP_POLL_S)

    def record() -> str:
        cancel.join()
        if not cancel.done:
            raise NoUseRetrying("the cancel-all was not confirmed")
        KalshiBroker(ledger(), one_attempt_client(), mode, subaccount).record_cancel_all(reason)
        return "updated"

    with signals_handled_by(signal.SIG_IGN, signal.SIGHUP, signal.SIGINT):
        flag = Step("halt flag", "it is NOT set, so a running bot may go on trading", set_flag, until, longest_wait=1)
        cancel = Step("cancel-all", "orders may still be resting", cancel_all, until, wait_429=CANCEL_ALL_SPACING_S)
        group = Step("order group", "NOT triggered, so an order sent during the halt may be resting", trigger_group, until)
        books = Step("ledger", "the cancels are confirmed but it still lists the orders as resting", record, until, longest_wait=1)
        steps = [flag, cancel, group, books]
        with contextlib.suppress(KeyboardInterrupt), signals_handled_by(signal.default_int_handler, signal.SIGINT):
            for step in steps:
                step.join()
        if not cancel.done:
            steps.remove(books)
        failed = [f"{s.name}: {s.unless_done} ({s.error})" for s in steps if not s.done]
        if failed:
            with contextlib.suppress(Exception):
                ledger().risk_event("halt_incomplete", f"{mode}: {'; '.join(failed)}"[:500])
    return failed
