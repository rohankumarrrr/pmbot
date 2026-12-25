import copy
import os
import signal
import sqlite3
import sys
import threading
import time
from contextlib import nullcontext

import httpx
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pmbot import cli, config, halt
from pmbot.execution.brokers import KalshiBroker, client_order_id
from pmbot.kalshi.client import KalshiClient, KalshiError
from pmbot.ledger.db import Ledger, now
from pmbot.risk import RiskManager
from test_core import sizing
from test_exchange import FakeExchange, P

CANCEL_ALL = ("DELETE", f"{P}/portfolio/events/orders")
TRIGGER = ("PUT", f"{P}/portfolio/order_groups/grp-1/trigger")
CREATE_GROUP = ("POST", f"{P}/portfolio/order_groups/create")
CREATE_ORDER = ("POST", f"{P}/portfolio/events/orders")
UNAVAILABLE = httpx.Response(503, json={"error": {"code": "service_unavailable"}})


class RealNetworkUsed(BaseException):
    pass


@pytest.fixture(autouse=True, scope="module")
def no_real_network():
    def refuse(*args):
        raise RealNetworkUsed
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(httpx.HTTPTransport, "handle_request", refuse)
        yield


@pytest.fixture(autouse=True)
def no_step_outlives_its_test(monkeypatch):
    yield
    steps = [t for t in threading.enumerate() if isinstance(t, halt.Step)]
    for step in steps:
        threading.Thread.join(step, 10)
    assert not [step.name for step in steps if step.is_alive()]


class SecondsSleptByThisThread(threading.local):
    now = 0.0

    def __init__(self, naps):
        self.naps = naps

    def sleep(self, seconds):
        if seconds == halt.GROUP_POLL_S:
            return time.sleep(0.005)
        self.naps.append((threading.current_thread().name, seconds))
        self.now += seconds


class OneCancelAllAMinuteExchange(FakeExchange):

    def __init__(self, public_key, clock):
        super().__init__(public_key)
        self.clock, self.mutex, self.last_cancel_all = clock, threading.RLock(), None
        self.before = self.after = lambda key: None

    def handler(self, req):
        key = (req.method, req.url.path)
        early = self.before(key)
        with self.mutex:
            if early is not None:
                self.requests.append(key)
                return early
            if key == CANCEL_ALL:
                self.subaccount = req.url.params.get("subaccount")
                if self.last_cancel_all is not None and self.clock.now - self.last_cancel_all < 60:
                    self.requests.append(key)
                    return httpx.Response(429, json={"error": {"code": "too_many_requests"}})
                self.last_cancel_all = self.clock.now
            resp = super().handler(req)
        self.after(key)
        return resp

    @property
    def resting(self):
        return [o["client_order_id"] for o in self.orders.values() if o["status"] == "resting"]

    def sent(self, key):
        return self.requests.count(key)


class Rig:

    def __init__(self, tmp_path, monkeypatch, mode):
        self.mode, self.path, self.monkeypatch = mode, tmp_path / "ledger.sqlite", monkeypatch
        key = Ed25519PrivateKey.generate()
        self.creds = tmp_path / mode
        self.creds.mkdir()
        (self.creds / "key_id").write_text("key-1")
        (self.creds / "private_key.pem").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        raw = copy.deepcopy(dict(config.load(f"config/{'settings' if mode == 'shadow' else mode}.yaml")))
        raw["ledger_path"], raw["kalshi"] = str(self.path), {**raw["kalshi"], "credentials_dir": str(tmp_path)}
        self.cfg_path = tmp_path / "config.yaml"
        self.cfg_path.write_text(yaml.safe_dump(raw))
        self.cfg = config.load(self.cfg_path)
        self.naps: list[tuple[str, float]] = []
        clock = SecondsSleptByThisThread(self.naps)
        monkeypatch.setattr(halt, "sleep", clock.sleep)
        monkeypatch.setattr(halt, "monotonic", lambda: clock.now)
        self.exchange = OneCancelAllAMinuteExchange(key.public_key(), clock)
        real = KalshiClient.from_key_file.__func__
        monkeypatch.setattr(KalshiClient, "from_key_file", classmethod(lambda cls, *a, **kw: real(
            cls, *a, **{"max_rps": 1e6, "transport": httpx.MockTransport(self.exchange.handler), **kw})))
        self.ledger = Ledger(self.path)
        self.ledger.insert("markets", {"ticker": "T-1", "event_ticker": "T", "series_ticker": "S", "status": "active"})

    def bot_in_another_process(self):
        from pmbot.runner import trading_client
        return KalshiBroker(Ledger(self.path), trading_client(self.cfg), self.mode, self.cfg.kalshi.subaccount)

    def with_orders(self):
        self.bot_in_another_process().place("d1", "T-1", "yes", 0.40, 10, 3600)
        self.bot_in_another_process().place("d2", "T-1", "no", 0.55, 10, 3600)
        assert len(self.exchange.resting) == 2
        self.exchange.requests.clear()
        return self

    def run(self, *args):
        self.monkeypatch.setattr(sys, "argv", ["pmbot", "--config", str(self.cfg_path), *args])
        cli.main()

    def statuses(self):
        return [r["status"] for r in self.ledger.query("SELECT status FROM orders ORDER BY decision_id")]

    def events(self):
        return [r["kind"] for r in self.ledger.query("SELECT kind FROM risk_events ORDER BY id")]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch, "demo").with_orders()


@pytest.mark.parametrize("mode", ["demo", "live"])
@pytest.mark.parametrize("reads", ["ok", "failing", "hanging"])
def test_halt_cancels_everything_and_never_reads_the_exchange(tmp_path, monkeypatch, capsys, mode, reads):
    rig = Rig(tmp_path, monkeypatch, mode).with_orders()
    release = threading.Event()

    def before(key):
        if key[0] == "GET" and reads != "ok":
            if reads == "hanging":
                release.wait(20)
            return UNAVAILABLE
    rig.exchange.before = before
    rig.run("halt", "smoke")
    release.set()
    assert sorted(rig.exchange.requests) == sorted([CANCEL_ALL, TRIGGER]) and rig.naps == []
    assert rig.exchange.subaccount == ("1" if mode == "live" else None)
    assert rig.exchange.resting == [] and rig.exchange.group_triggered
    assert rig.statuses() == ["cancelled", "cancelled"]
    assert rig.ledger.get_state(f"last_cancel_all:{mode}")
    assert sorted(rig.events()) == ["cancel_all", "halt"]
    assert capsys.readouterr().out.endswith("halted; all resting orders cancelled\n")


def test_a_running_bot_reads_the_flag_and_resume_clears_it(rig):
    risk = RiskManager(Ledger(rig.path), rig.cfg, "demo", 1000.0)
    assert risk.review(sizing(10), "T-1", "T").ok
    rig.run("halt", "smoke")
    assert risk.halted == risk.check_account() == "smoke"
    assert risk.review(sizing(10), "T-1", "T").reasons == ["halted"]
    reset = ("PUT", f"{P}/portfolio/order_groups/grp-1/reset")
    rig.exchange.before = lambda key: httpx.Response(200, json={}) if key == reset else None
    rig.run("resume")
    assert risk.halted is None and rig.exchange.sent(reset) == 1


RESET = ("PUT", f"{P}/portfolio/order_groups/grp-1/reset")
DROPPED = "the exchange acts on the trigger but its answer is lost"


@pytest.mark.parametrize("cancel_all", ["accepted", "refused"])
@pytest.mark.parametrize("resumed", [
    "before the bot's cancel-all",
    "during the bot's cancel-all",
    "during the bot's trigger",
    "between two tries of the bot's trigger",
    DROPPED,
    "after the bot's cancel-all",
])
def test_orders_rest_again_after_a_self_halt_is_resumed(rig, monkeypatch, cancel_all, resumed):
    RiskManager(rig.ledger, rig.cfg, "demo", 1000.0).halt("daily loss")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    resumes = []

    def resume_once():
        if not resumes:
            resumes.append(1)
            rig.run("resume")

    def exchange(key):
        if key == RESET:
            rig.exchange.group_triggered = False
            return httpx.Response(200, json={})
        if key == CANCEL_ALL:
            if resumed == "during the bot's cancel-all":
                resume_once()
            return UNAVAILABLE if cancel_all == "refused" else None
        if key == TRIGGER and resumed == "during the bot's trigger":
            resume_once()
        if key == TRIGGER and resumed == "between two tries of the bot's trigger" and not resumes:
            resume_once()
            return UNAVAILABLE

    def answer_lost(key):
        if key == TRIGGER and resumed == DROPPED:
            resume_once()
            rig.exchange.group_triggered = True
            raise httpx.ReadError("connection reset")

    rig.exchange.before, rig.exchange.after = exchange, answer_lost
    if resumed.startswith("before"):
        resume_once()
    with nullcontext() if cancel_all == "accepted" and resumed != DROPPED else pytest.raises((KalshiError, httpx.ReadError)):
        rig.bot_in_another_process().cancel_all("daily loss")
    if resumed.startswith("after"):
        assert rig.exchange.group_triggered
        resume_once()
    rig.exchange.before = rig.exchange.after = lambda key: None
    assert resumes and not rig.exchange.group_triggered
    assert rig.bot_in_another_process().place("d3", "T-1", "yes", 0.40, 10, 3600)
    assert rig.exchange.resting[-1:] == [client_order_id("d3")]


def test_a_halt_typed_while_the_bot_undoes_its_trigger_leaves_the_group_triggered(rig):
    risk = RiskManager(rig.ledger, rig.cfg, "demo", 1000.0)
    risk.halt("daily loss")

    def exchange(key):
        if key == TRIGGER and rig.exchange.sent(TRIGGER) == 0:
            risk.resume()
        if key == RESET:
            risk.halt("typed by hand")
            rig.exchange.group_triggered = False
            return httpx.Response(200, json={})
    rig.exchange.before = exchange
    rig.bot_in_another_process().cancel_all("daily loss")
    assert risk.halted == "typed by hand" and rig.exchange.group_triggered


def start_sending(rig, decision, stuck_at):
    reached, go_on = threading.Event(), threading.Event()
    before = rig.exchange.before

    def hold(key):
        if key == stuck_at:
            reached.set()
            go_on.wait(10)
        return before(key)
    rig.exchange.before = hold
    result = []
    bot = threading.Thread(target=lambda: result.append(
        rig.bot_in_another_process().place(decision, "T-1", "yes", 0.41, 10, 3600)))
    bot.start()
    assert reached.wait(10)

    def arrive():
        go_on.set()
        bot.join(10)
        return result[0]
    return arrive


@pytest.mark.parametrize("arrives", ["before the group trigger", "after the group trigger"])
def test_an_order_already_on_its_way_when_the_halt_begins_does_not_rest(rig, arrives):
    cancelled, order_in, late = threading.Event(), threading.Event(), []
    rig.exchange.before = lambda key: (order_in if arrives.startswith("before") else cancelled).wait(10) and None if key == TRIGGER else None
    arrive = start_sending(rig, "late", stuck_at=CREATE_ORDER)

    def after(key):
        if key == CANCEL_ALL:
            cancelled.set()
        if key == (CANCEL_ALL if arrives.startswith("before") else TRIGGER):
            late.append(arrive())
            late.append(list(rig.exchange.resting))
            order_in.set()
    rig.exchange.after = after
    rig.run("halt")
    assert late == (["pm-late", ["pm-late"]] if arrives == "before the group trigger" else [None, []])
    assert rig.exchange.resting == []
    assert rig.exchange.sent(CANCEL_ALL) == 1


def test_an_order_recorded_after_the_halt_flag_is_never_sent(rig):
    RiskManager(rig.ledger, rig.cfg, "demo", 0.0).halt("smoke")
    assert rig.bot_in_another_process().place("late", "T-1", "yes", 0.41, 10, 3600) is None
    assert rig.exchange.requests == []
    assert rig.ledger.one("SELECT status FROM orders WHERE decision_id='late'")["status"] == "rejected"


@pytest.fixture
def new_bot(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, "demo")
    rig.no_group_seen = threading.Event()
    real = Ledger.get_state

    def get_state(self, key, default=None):
        value = real(self, key, default)
        if key == "order_group:demo" and threading.current_thread().name == "order group":
            rig.no_group_seen.set()
        return value
    monkeypatch.setattr(Ledger, "get_state", get_state)
    return rig


def test_a_group_made_during_the_halt_is_triggered_with_retries_while_the_cancel_all_still_fails(new_bot):
    triggered, refusals, arrived = threading.Event(), [], []

    def before(key):
        if key == CANCEL_ALL and not arrived:
            new_bot.no_group_seen.wait(10)
            arrived.append(arrive())
            triggered.wait(5)
            return UNAVAILABLE
        if key == CANCEL_ALL and not triggered.is_set():
            return UNAVAILABLE
        if key == TRIGGER and not refusals:
            refusals.append(key)
            return UNAVAILABLE
    new_bot.exchange.before = before
    new_bot.exchange.after = lambda key: triggered.set() if key == TRIGGER else None
    arrive = start_sending(new_bot, "first", stuck_at=CREATE_GROUP)
    new_bot.run("halt")
    assert new_bot.exchange.sent(TRIGGER) == 2 and new_bot.exchange.sent(CANCEL_ALL) == 2
    assert new_bot.exchange.resting == []


def test_a_first_order_still_waiting_for_its_group_is_waited_for(new_bot):
    arrive = start_sending(new_bot, "first", stuck_at=CREATE_GROUP)
    new_bot.exchange.after = lambda key: threading.Timer(0.3, arrive).start() if key == CANCEL_ALL else None
    new_bot.run("halt")
    arrive()
    assert new_bot.exchange.sent(TRIGGER) == 1 and new_bot.exchange.resting == []


def test_an_order_row_left_by_an_old_crash_does_not_hold_up_the_halt(new_bot):
    long_ago = now() - halt.LONGEST_SEND_S - 1
    new_bot.ledger.insert("orders", {"client_order_id": "pm-crash", "decision_id": "crash", "ticker": "T-1", "side": "yes", "price": 0.4,
                                     "contracts": 10, "mode": "demo", "status": "submitting", "created_ts": long_ago,
                                     "expires_ts": long_ago + 900, "updated_ts": long_ago})
    new_bot.run("halt")
    assert new_bot.exchange.requests == [CANCEL_ALL]


@pytest.mark.parametrize("failure", ["503", "dropped"])
def test_failing_writes_are_retried_with_growing_waits_until_they_work(rig, capsys, failure):
    tries = {CANCEL_ALL: 0, TRIGGER: 0}

    def before(key):
        tries[key] += 1
        if tries[key] <= 4:
            if failure == "dropped":
                raise httpx.ConnectError("connection refused")
            return UNAVAILABLE
    rig.exchange.before = before
    rig.run("halt")
    assert tries == {CANCEL_ALL: 5, TRIGGER: 5}
    for step in ("cancel-all", "order group"):
        assert [s for name, s in rig.naps if name == step] == [1, 2, 4, 8]
    assert rig.exchange.resting == [] and rig.statuses() == ["cancelled", "cancelled"]
    out = capsys.readouterr().out
    assert "cancel-all: FAILED, trying again in 8 s" in out and out.endswith("halted; all resting orders cancelled\n")


def test_a_cancel_that_is_never_confirmed_is_reported_and_leaves_the_flag_set(rig, capsys):
    rig.exchange.before = lambda key: UNAVAILABLE
    with pytest.raises(SystemExit) as stop:
        rig.run("halt", "smoke")
    said = str(stop.value.code)
    assert said.startswith("HALT NOT CONFIRMED") and "orders may still be resting" in said and "503" in said
    assert "NOT triggered" in said and "halt flag" not in said and "lapse within 15 minutes" in said
    assert "all resting orders cancelled" not in capsys.readouterr().out
    assert rig.ledger.get_state("halted:demo") == "smoke"
    assert rig.statuses() == ["resting", "resting"] and not rig.ledger.get_state("last_cancel_all:demo")
    assert rig.events()[-1] == "halt_incomplete"
    waits = [s for name, s in rig.naps if name == "cancel-all"]
    assert waits[:6] == [1, 2, 4, 8, 15, 15] and max(waits) == 15 and 240 < sum(waits) <= halt.GIVE_UP_S


@pytest.mark.parametrize("broken, says", [(CANCEL_ALL, "orders may still be resting"), (TRIGGER, "NOT triggered")])
def test_one_unconfirmed_step_is_enough_to_fail(rig, broken, says):
    rig.exchange.before = lambda key: UNAVAILABLE if key == broken else None
    with pytest.raises(SystemExit) as stop:
        rig.run("halt")
    said = str(stop.value.code)
    assert says in said and said.count("\n  - ") == 1
    assert rig.exchange.resting == []


def test_a_cancel_all_refused_by_the_one_a_minute_limit_is_sent_again_after_a_minute(rig, capsys):
    rig.exchange.last_cancel_all = -10.0
    rig.run("halt")
    assert rig.exchange.sent(CANCEL_ALL) == 2 and rig.exchange.sent(TRIGGER) == 1
    assert rig.naps == [("cancel-all", 61)]
    assert rig.exchange.resting == [] and rig.statuses() == ["cancelled", "cancelled"]
    assert "cancel-all: FAILED, trying again in 61 s" in capsys.readouterr().out


def test_a_locked_ledger_holds_up_neither_cancel(rig, monkeypatch, capsys):
    monkeypatch.setattr(halt, "LEDGER_BUSY_MS", 20)
    writer = sqlite3.connect(rig.path, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO kv (key, value) VALUES ('busy', '1')")
    seen, both = {}, threading.Barrier(2, action=lambda: writer.execute("COMMIT"))

    def after(key):
        seen[key] = rig_ledger_flag()
        both.wait(10)

    def rig_ledger_flag():
        return Ledger(rig.path).get_state("halted:demo")
    rig.exchange.after = after
    rig.run("halt", "smoke")
    assert seen == {CANCEL_ALL: None, TRIGGER: None}
    assert rig.ledger.get_state("halted:demo") == "smoke" and rig.statuses() == ["cancelled", "cancelled"]
    assert capsys.readouterr().out.endswith("halted; all resting orders cancelled\n")


def test_a_ledger_that_stays_locked_is_reported(rig, monkeypatch):
    monkeypatch.setattr(halt, "LEDGER_BUSY_MS", 1)
    monkeypatch.setattr(halt, "GIVE_UP_S", 5)
    writer = sqlite3.connect(rig.path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO kv (key, value) VALUES ('busy', '1')")
    with pytest.raises(SystemExit) as stop:
        rig.run("halt")
    said = str(stop.value.code)
    assert "halt flag: it is NOT set" in said and "still lists the orders as resting" in said and "locked" in said
    assert rig.exchange.resting == [] and rig.exchange.group_triggered
    assert {s for _, s in rig.naps} == {1}


def test_without_a_key_the_flag_is_still_set(rig):
    (rig.creds / "key_id").unlink()
    with pytest.raises(SystemExit) as stop:
        rig.run("halt", "smoke")
    assert "orders may still be resting (demo mode needs" in str(stop.value.code) and rig.naps == []
    assert rig.ledger.get_state("halted:demo") == "smoke" and rig.exchange.requests == []


def test_a_missing_key_is_reported_at_once_and_not_after_the_locked_ledger(rig, monkeypatch, capsys):
    monkeypatch.setattr(halt, "LEDGER_BUSY_MS", 1)
    monkeypatch.setattr(halt, "GIVE_UP_S", 5)
    (rig.creds / "key_id").unlink()
    writer = sqlite3.connect(rig.path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO kv (key, value) VALUES ('busy', '1')")
    with pytest.raises(SystemExit):
        rig.run("halt")
    out = capsys.readouterr().out
    assert 0 <= out.find("cancel-all: FAILED, giving up: demo mode needs") < out.find("halt flag: FAILED, giving up")


def test_from_the_wrong_folder_the_halt_still_cancels_but_is_not_confirmed(rig, tmp_path, monkeypatch):
    raw = yaml.safe_load(rig.cfg_path.read_text())
    rig.cfg_path.write_text(yaml.safe_dump({**raw, "ledger_path": "data/ledger.sqlite"}))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with pytest.raises(SystemExit) as stop:
        rig.run("halt")
    said = str(stop.value.code)
    assert f"halt flag: it is NOT set, so a running bot may go on trading (no ledger at {elsewhere}" in said and "NOT triggered" in said
    assert rig.exchange.resting == [] and rig.naps == []
    assert list(elsewhere.iterdir()) == []


def test_pressing_ctrl_c_twice_still_says_what_is_not_confirmed(rig, monkeypatch):
    test_over = threading.Event()
    press_ctrl_c = lambda: os.kill(os.getpid(), signal.SIGINT)
    real = Ledger.risk_event

    def risk_event(self, kind, detail):
        if kind == "halt_incomplete":
            press_ctrl_c()
        real(self, kind, detail)
    monkeypatch.setattr(Ledger, "risk_event", risk_event)

    join = halt.Step.join

    def interrupted_join(self, timeout=None):
        if self.name == "cancel-all" and threading.current_thread() is threading.main_thread():
            press_ctrl_c()
        join(self, timeout)
    monkeypatch.setattr(halt.Step, "join", interrupted_join)
    rig.exchange.before = lambda key: test_over.wait(20) and None if key == CANCEL_ALL else None
    handler = signal.getsignal(signal.SIGINT)
    with pytest.raises(SystemExit) as stop:
        rig.run("halt")
    last_event = rig.events()[-1]
    test_over.set()
    assert "orders may still be resting (not finished)" in str(stop.value.code)
    assert last_event == "halt_incomplete" and signal.getsignal(signal.SIGINT) is handler


def test_ctrl_c_as_the_cancel_all_is_confirmed_does_not_lose_the_ledger_step(rig, monkeypatch):
    real = halt.Step.join

    def join(self, timeout=None):
        real(self, timeout)
        if self.name == "cancel-all" and threading.current_thread() is threading.main_thread():
            raise KeyboardInterrupt
    monkeypatch.setattr(halt.Step, "join", join)
    monkeypatch.setattr(KalshiBroker, "record_cancel_all", lambda self, reason: threading.Event().wait(1))
    with pytest.raises(SystemExit) as stop:
        rig.run("halt")
    assert "it still lists the orders as resting (not finished)" in str(stop.value.code)


def test_an_empty_reason_still_halts(rig):
    rig.run("halt", "")
    assert RiskManager(Ledger(rig.path), rig.cfg, "demo", 1000.0).review(sizing(10), "T-1", "T").reasons == ["halted"]


def test_a_closed_terminal_does_not_stop_the_retries(rig):
    hangups, tries = [], []

    def before(key):
        if key == CANCEL_ALL:
            tries.append(key)
            if len(tries) < 3:
                os.kill(os.getpid(), signal.SIGHUP)
                return UNAVAILABLE
    rig.exchange.before = before
    in_test_runner = signal.signal(signal.SIGHUP, lambda *_: hangups.append("killed"))
    try:
        rig.run("halt")
    finally:
        signal.signal(signal.SIGHUP, in_test_runner)
    assert len(tries) == 3 and hangups == [] and rig.exchange.resting == []


def test_shadow_halt_touches_only_the_ledger(tmp_path, monkeypatch, capsys):
    rig = Rig(tmp_path, monkeypatch, "shadow")
    rig.ledger.insert("orders", {"client_order_id": "pm-a", "decision_id": "a", "ticker": "T-1", "side": "yes", "price": 0.4,
                                 "contracts": 10, "mode": "shadow", "status": "resting", "created_ts": 1, "expires_ts": 2, "updated_ts": 1})
    rig.run("halt", "smoke")
    assert rig.ledger.get_state("halted:shadow") == "smoke" and rig.statuses() == ["cancelled"]
    assert rig.events() == ["halt"] and capsys.readouterr().out == "halted; all resting orders cancelled\n"
