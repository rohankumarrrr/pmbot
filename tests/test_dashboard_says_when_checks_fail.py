from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pmbot import config, consistency, overrides
from pmbot.ledger.db import Ledger
from pmbot.sbe_demo import DEMO_SCHEMA
from pmbot.web import collectors
from test_web_dashboard import _build_synthetic_workspace

JS_DIR = Path(__file__).resolve().parents[1] / "src/pmbot/web/static/js"


class DisagreeingExchange:
    def orders(self, **_):
        return [{"client_order_id": "pm-unknown", "order_id": "ex-1", "status": "resting"}]

    def fills(self, **_):
        return []


def gate(cards, gate_id):
    return next(g for g in cards["gates"] if g["id"] == gate_id)


def test_the_page_says_so_when_the_demo_bots_records_do_not_match(tmp_path, monkeypatch):
    ws = _build_synthetic_workspace(tmp_path)
    ledger = Ledger(tmp_path / "data" / "ledger_demo.sqlite")

    def demo_bot():
        return collectors.collect_bot_ledger("demo", ws / "config" / "demo.yaml", root_dir=ws, provenance="DEMO_FAKE_MONEY")

    consistency.check_and_react(ledger, DisagreeingExchange(), "demo")
    bot = demo_bot()
    assert bot["consistency"] == "STREAK:1"
    card = gate(collectors.collect_gates_and_research(ws, {}, {"demo": bot}), "gate1")
    assert card["status"] == "CHECK" and not card["criteria"][2]["met"]

    monkeypatch.setattr(DisagreeingExchange, "orders", lambda self, **_: [])
    consistency.check_and_react(ledger, DisagreeingExchange(), "demo")
    assert demo_bot()["consistency"] == "CONSISTENT"


def test_settings_changed_and_groups_paused_while_running_are_listed(tmp_path):
    ws = _build_synthetic_workspace(tmp_path)
    ledger = Ledger(tmp_path / "data" / "ledger.sqlite")
    base = dict(config.load(ws / "config" / "settings.yaml")["lp"])

    def paper_bot():
        return collectors.collect_bot_ledger("paper", ws / "config" / "settings.yaml", root_dir=ws, provenance="PAPER_SIM")

    assert paper_bot()["runtime_overrides"] == []
    overrides.put(ledger, "shadow", base, "lp.max_markets_per_family", base["max_markets_per_family"] + 1)
    overrides.pause(ledger, "shadow", base, "KXAAAGAS")
    ledger.set_state("overrides:shadow", {**overrides.load(ledger, "shadow"), "no_longer_a_setting": 1})
    bot = paper_bot()
    assert bot["paused_families"] == [*(base.get("exclude_families") or []), "KXAAAGAS"]
    assert bot["runtime_overrides"] == [
        {"setting": "lp.exclude_families", "config": base["exclude_families"], "now": bot["paused_families"]},
        {"setting": "lp.max_markets_per_family", "config": base["max_markets_per_family"], "now": base["max_markets_per_family"] + 1},
    ]


@pytest.fixture
def old_bots_server(tmp_path, monkeypatch):
    server = tmp_path / "server"
    (server / "pmbot" / "data").mkdir(parents=True)
    (server / "pmbot" / ".venv" / "bin").mkdir(parents=True)
    (server / "pmbot" / ".venv" / "bin" / "python").symlink_to(sys.executable)
    home = tmp_path / "home"
    (home / ".config" / "pmbot").mkdir(parents=True)
    (home / ".config" / "pmbot" / "server").write_text("made-up-host\n")
    monkeypatch.setattr(collectors.Path, "home", lambda: home)
    run = subprocess.run
    monkeypatch.setattr(collectors.subprocess, "run", lambda argv, **kw: run(["sh", "-c", argv[-1]], cwd=server, **kw))
    return Ledger(server / "pmbot" / "data" / "ledger_live.sqlite")


def test_the_old_live_bots_failed_record_check_is_read_from_its_server(tmp_path, old_bots_server):
    ws = _build_synthetic_workspace(tmp_path / "ws")
    consistency.check_and_react(old_bots_server, DisagreeingExchange(), "live")
    live = collectors.collect_live_remote(ws)
    assert live["source"] == "live_readonly_ssh"
    assert live["consistency"] == "STREAK:1"


def fill(ledger, ticker, side, price, contracts, market):
    ledger.insert("markets", {"ticker": ticker, "event_ticker": ticker, "title": ticker, **market})
    ledger.insert("orders", {"client_order_id": f"pm-{ticker}", "decision_id": ticker, "ticker": ticker, "side": side, "price": price,
                             "contracts": contracts, "mode": "live", "status": "filled", "created_ts": 1})
    ledger.insert("fills", {"id": f"f-{ticker}", "client_order_id": f"pm-{ticker}", "ticker": ticker, "side": side, "price": price,
                            "contracts": contracts, "fee": 0.0, "ts": 2, "simulated": 0})


def test_a_fresh_read_of_the_old_live_bot_replaces_every_figure(tmp_path, old_bots_server):
    ws = _build_synthetic_workspace(tmp_path / "ws")
    old_bots_server.set_state("initial_cash:live", 30.0)
    old_bots_server.execute("INSERT INTO equity_history VALUES (?,?,?,?,?,?,?,?)", ("live", 100, 21.0, 3.5, 24.5, 0.0, 1.75, 1.25))
    fill(old_bots_server, "SYNTH-LOST", "yes", 0.60, 10, {"status": "finalized", "result": "no"})
    fill(old_bots_server, "SYNTH-WON", "no", 0.75, 8, {"status": "finalized", "result": "no"})
    fill(old_bots_server, "SYNTH-OPEN", "yes", 0.40, 5, {"status": "active"})
    live = collectors.collect_live_remote(ws)
    figures = ("initial_bankroll", "equity", "cash", "open_positions_count", "open_cost", "open_value", "unrealized_pnl", "realized_pnl", "estimated_rewards")
    assert [live[k] for k in figures] == [30.0, 24.5, 21.0, 1, 2.0, 3.5, 1.5, -4.0, 1.75]
    assert live["verified_credits_usd"] == 1.55

    (ws / "docs" / "STATUS.md").unlink()
    live = collectors.collect_live_remote(ws)
    assert live["available"] is True and live["equity"] == 24.5
    assert live["verified_credits_usd"] is None and live["credited_usd"] == 1.25


def test_figures_from_the_written_status_report_are_only_those_it_holds(tmp_path):
    ws = _build_synthetic_workspace(tmp_path)
    live = collectors.collect_live_remote(ws, allow_ssh=False)
    assert live["source"] == "status_md_fallback"
    assert [live[k] for k in ("equity", "cash", "verified_credits_usd")] == [12.34, 11.02, 1.55]
    unknown = ("initial_bankroll", "open_positions_count", "open_cost", "open_value", "unrealized_pnl", "realized_pnl", "estimated_rewards", "consistency")
    assert {live.get(k) for k in unknown} == {None}


def test_without_a_report_or_a_server_the_old_bot_has_no_figures(tmp_path):
    ws = _build_synthetic_workspace(tmp_path)
    (ws / "docs" / "STATUS.md").unlink()
    live = collectors.collect_live_remote(ws, allow_ssh=False)
    assert live["available"] is False
    assert not [k for k, v in live.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    card = gate(collectors.collect_gates_and_research(ws, {}, {"live": live}), "lp_live_test")
    assert "$" not in card["summary"].replace("$1", "")


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("live, sentence", [
    ({"verified_credits_usd": 1.25, "estimated_rewards": 1.75}, "Kalshi paid $1.25 against the bot's estimate of $1.75, across 4 of 4 reward programs"),
    ({"available": False}, "Kalshi paid the rewards it owed, across 4 of 4 reward programs"),
])
def test_the_rewards_test_card_reads_well_with_and_without_figures(tmp_path, live, sentence):
    snapshot = collectors.collect_gates_and_research(tmp_path, {}, {"live": live})
    assert sentence in page_after_rendering("labs", snapshot, 'document.getElementById("labs-gates-grid").textContent')


BOTS_TAB = """["fleet-callout", "fleet-kpis", "fleet-pos-table", "fleet-rest-table", "fleet-controls-body"]
    .map((id) => document.getElementById(id).textContent).join(" ")"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("bot", ["live", "paper", "twin", "demo"])
def test_the_bots_tab_makes_no_claims_about_a_bot_it_cannot_read(bot):
    snapshot = {"fleet": {bot: {"id": bot, "available": False}, "sbe_live": {"available": True, "status": "running"}}}
    page = page_after_rendering("fleet", snapshot, f"[{BOTS_TAB}, document.getElementById('fleet-ledger-body').hidden]", bot)
    assert page[1] is True
    assert "This bot's records aren't available right now." in page[0]
    for claim in ("$0.00", "No contracts held", "No orders", "exactly as its settings file says", "may trade in any group"):
        assert claim not in page[0]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_bots_tab_leaves_figures_the_written_report_lacks_blank(tmp_path):
    live = collectors.collect_live_remote(_build_synthetic_workspace(tmp_path), allow_ssh=False)
    snapshot = {"fleet": {"live": live, "sbe_live": {"available": True, "status": "running"}}}
    page = page_after_rendering("fleet", snapshot, BOTS_TAB, "live")
    assert "$12.34" in page and "Locked-in profit/loss ? --" in page
    for claim in ("$0.00", "0 positions", "0 orders", "No contracts held", "exactly as its settings file says", "may trade in any group"):
        assert claim not in page


PASSED = ("fee_guard", {"ok": True, "series_checked": 14, "violations": []})
FAILED = ("fee_guard", {"ok": False, "series_checked": 14, "violations": [{"series_ticker": "KXSYNTH"}]})
CRASHED = ("fee_guard_error", "ConnectError('synthetic')")


def demo_with_fee_checks(tmp_path, events):
    path = tmp_path / "sbe_demo.sqlite"
    con = sqlite3.connect(path)
    con.executescript(DEMO_SCHEMA)
    for i in range(61):
        con.execute("INSERT INTO sbe_demo_reconcile VALUES (?,?,?,?,?,?,?,?,?)", (time.time() - i * HOUR, 1, 1, 0, 0, 0, 250.0, 0.0, "og-1"))
    for i in range(12):
        con.execute("INSERT INTO sbe_demo_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"f-{i}", "sbe-lip-1", "ex-2", "lip", "MKT-B", "no", 0.60, 2.0, 0.0, time.time(), "ws"))
    for i, (kind, detail) in enumerate(events):
        con.execute("INSERT INTO sbe_demo_events (ts, kind, detail) VALUES (?,?,?)",
                    (i, kind, detail if isinstance(detail, str) else json.dumps(detail, separators=(",", ":"))))
    con.commit()
    con.close()
    return collectors.collect_sbe_demo(tmp_path, path)


@pytest.mark.parametrize("events, state, met", [
    ([FAILED, PASSED], "passed", True),
    ([PASSED, FAILED], "failed", False),
    ([PASSED, CRASHED], "not_checked", False),
    ([], "not_checked", False),
])
def test_only_a_passed_fee_check_counts_towards_the_demo_gate(tmp_path, events, state, met):
    demo = demo_with_fee_checks(tmp_path, events)
    assert demo["fee_check"] == state
    card = gate(collectors.collect_gates_and_research(tmp_path, {}, {}, sbe_demo=demo), "sbe_demo_exec")
    assert card["criteria"][0]["met"] is met
    assert card["status"] == ("PASS" if met else "RUNNING")


PAGE = """
class Node {
  constructor(tag) { this.tag = tag; this.kids = []; this.own = ""; this.style = {}; this.dataset = {}; this.attributes = {};
    this.classList = { add() {}, remove() {}, toggle() {}, contains: () => false }; }
  static of(kid) { return kid instanceof Node ? kid : Object.assign(new Node("#text"), { own: String(kid) }); }
  append(...kids) { this.kids.push(...kids.map(Node.of)); }
  prepend(...kids) { this.kids.unshift(...kids.map(Node.of)); }
  replaceChildren(...kids) { this.kids = []; this.append(...kids); }
  set textContent(text) { this.kids = []; this.own = text == null ? "" : String(text); }
  get textContent() { return this.own + this.kids.map((k) => k.textContent).join(" "); }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  addEventListener() {}
  contains() { return false; }
  querySelector() { return new Node("div"); }
  querySelectorAll() { return []; }
  find(test) { return test(this) ? [this] : this.kids.flatMap((k) => k.find(test)); }
}
const byId = new Map();
global.window = global;
global.matchMedia = () => ({ matches: false, addEventListener() {} });
global.getComputedStyle = () => ({ getPropertyValue: () => "" });
global.document = {
  documentElement: new Node("html"), body: new Node("body"),
  createElement: (tag) => new Node(tag), createElementNS: (_ns, tag) => new Node(tag),
  createDocumentFragment: () => new Node("#fragment"),
  createTextNode: (text) => Object.assign(new Node("#text"), { own: text }),
  getElementById: (id) => byId.get(id) ?? byId.set(id, new Node("div")).get(id),
  addEventListener() {}, querySelector: () => null, querySelectorAll: () => [],
};
"""


def page_after_rendering(view, snapshot, wanted, fleet_bot=None):
    source = "\n".join([
        PAGE,
        (JS_DIR / "core.js").read_text(encoding="utf-8"),
        "let render, wire; PM.registerView = (_name, view) => { ({ render, wire } = view); };",
        (JS_DIR / "views" / f"{view}.js").read_text(encoding="utf-8"),
        f"PM.state.snapshot = {json.dumps(snapshot)}; PM.state.fleetBot = {json.dumps(fleet_bot)};",
        f"render(); console.log(JSON.stringify({wanted}));",
    ])
    run = subprocess.run(["node", "-"], input=source, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("events, fact, badge_text, bad", [
    ([PASSED], "Passing: no order would pay a fee", "Fee check", False),
    ([FAILED], "Failed: some market series it trades now charge a fee, so its crypto and weather orders are paused", "Fee check failed", True),
    ([CRASHED], "Not known: the latest check hasn't finished", "Fee check didn't finish", True),
])
def test_the_bots_tab_shows_a_failed_fee_check_as_failed(tmp_path, events, fact, badge_text, bad):
    demo = demo_with_fee_checks(tmp_path, events)
    kind, detail = events[-1]
    risk = {"ts": 1, "kind": kind, "detail": detail if isinstance(detail, str) else json.dumps(detail, separators=(",", ":"))}
    snapshot = {"fleet": {"sbe_live": {"available": True, "status": "running", "risk_events": [risk]}}, "sbe_demo": demo}
    panel, badges = page_after_rendering("fleet", snapshot, """[
        document.getElementById("fleet-sbe-demo").textContent,
        document.getElementById("fleet-real-risk-table").find((n) => String(n.className).includes("badge")).map((b) => [b.textContent, b.className]),
    ]""")
    assert fact in panel
    assert [b[0] for b in badges] == [badge_text]
    assert ("badge-bad" in badges[0][1]) is bad


HOUR = 3600.0


def demo_with_record_checks(tmp_path, checks):
    path = tmp_path / "sbe_demo.sqlite"
    con = sqlite3.connect(path)
    con.executescript(DEMO_SCHEMA)
    now = time.time()
    for hours_ago, orphans, stale in checks:
        con.execute("INSERT INTO sbe_demo_reconcile VALUES (?,?,?,?,?,?,?,?,?)",
                    (now - hours_ago * HOUR, 1, 1, orphans, stale, orphans + stale, 250.0, 0.0, "og-1"))
    for i in range(12):
        con.execute("INSERT INTO sbe_demo_fills VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"f-{i}", "sbe-lip-1", "ex-2", "lip", "MKT-B", "no", 0.60, 2.0, 0.0, now, "ws"))
    con.execute("INSERT INTO sbe_demo_events (ts, kind, detail) VALUES (?,?,?)", (now, PASSED[0], json.dumps(PASSED[1])))
    con.commit()
    con.close()
    return collectors.collect_sbe_demo(tmp_path, path)


def hourly(first, last=0, orphans=0, stale=0):
    return [(h, orphans, stale) for h in range(first, last - 1, -1)]


LAST_20_MINUTES = [(minute / 60, 0, 0) for minute in range(20, -1, -1)]


@pytest.mark.parametrize("checks, checked_hours, clean_hours, met", [
    (hourly(60), 60, 60, True),
    ([*hourly(90, 61), (60, 1, 2), *hourly(59)], 90, 60, True),
    ([*hourly(90, 48), (47, 1, 0), *hourly(46)], 90, 47, False),
    ([*hourly(90, 48), (47, 0, 1), *hourly(46)], 90, 47, False),
    ([(h, h % 5 == 1, 0) for h in range(60, -1, -1)], 60, 1, False),
    ([*hourly(90, 1), (0, 1, 0)], 90, 0, False),
    ([(60, 0, 0), (30, 0, 0), (0, 0, 0)], 0, 0, False),
    ([], 0, 0, False),
])
def test_the_demo_gate_needs_48_hours_of_checks_without_a_mismatch(tmp_path, checks, checked_hours, clean_hours, met):
    demo = demo_with_record_checks(tmp_path, checks)
    card = gate(collectors.collect_gates_and_research(tmp_path, {}, {}, sbe_demo=demo), "sbe_demo_exec")
    assert card["criteria"][2]["met"] is (checked_hours >= 48)
    assert card["criteria"][3]["met"] is met
    assert card["status"] == ("PASS" if met else "RUNNING")
    assert card["summary"].startswith(f"{checked_hours:.1f}h / 48h")
    assert f", none for {clean_hours:.1f}h)" in card["summary"]


@pytest.mark.parametrize("checks, checked_hours", [
    pytest.param([*hourly(60, 48), *LAST_20_MINUTES], 20 / 60, id="off for most of the 48 hours"),
    pytest.param(hourly(140, 72), 0, id="stopped three days ago"),
    pytest.param(hourly(60, 2), 0, id="stopped two hours ago"),
    pytest.param([*hourly(90, 31), *hourly(29)], 29, id="one check missed"),
    pytest.param([*hourly(60, 58), (-0.01, 1, 0)], 0, id="a check lands while the page is reading"),
])
def test_time_without_a_check_counts_towards_neither_48_hours(tmp_path, checks, checked_hours):
    demo = demo_with_record_checks(tmp_path, checks)
    card = gate(collectors.collect_gates_and_research(tmp_path, {}, {}, sbe_demo=demo), "sbe_demo_exec")
    assert [c["met"] for c in card["criteria"]] == [True, True, False, False]
    assert card["status"] == "RUNNING"
    assert card["progress_pct"] == pytest.approx(100 * checked_hours / 48, abs=0.1)
    assert card["summary"].startswith(f"{checked_hours:.1f}h / 48h")
    assert f", none for {checked_hours:.1f}h)" in card["summary"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("checks, sentence", [
    (hourly(60), "Records were checked against the exchange 61 times; no mismatch in the last 60.0 hours."),
    ([*hourly(60, 1), (0, 1, 1)], "Records were checked against the exchange 61 times; the latest check found 2 mismatches."),
    ([(0, 0, 0)], "Records were checked against the exchange 1 time; no mismatch in the last 0.0 hours."),
    ([], "Its records haven't been checked against the exchange yet."),
])
def test_the_demo_gate_card_describes_its_record_checks_truthfully(tmp_path, checks, sentence):
    demo = demo_with_record_checks(tmp_path, checks)
    snapshot = collectors.collect_gates_and_research(tmp_path, {}, {}, sbe_demo=demo)
    page = page_after_rendering("labs", snapshot, 'document.getElementById("labs-gates-grid").textContent')
    assert sentence in page
    assert "every check for the last 48 hours or more" in page
