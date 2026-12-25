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


def test_the_old_live_bots_failed_record_check_is_read_from_its_server(tmp_path, monkeypatch):
    ws = _build_synthetic_workspace(tmp_path / "ws")
    server = tmp_path / "server"
    (server / "pmbot" / "data").mkdir(parents=True)
    (server / "pmbot" / ".venv" / "bin").mkdir(parents=True)
    (server / "pmbot" / ".venv" / "bin" / "python").symlink_to(sys.executable)
    ledger = Ledger(server / "pmbot" / "data" / "ledger_live.sqlite")
    consistency.check_and_react(ledger, DisagreeingExchange(), "live")

    home = tmp_path / "home"
    (home / ".config" / "pmbot").mkdir(parents=True)
    (home / ".config" / "pmbot" / "server").write_text("made-up-host\n")
    monkeypatch.setattr(collectors.Path, "home", lambda: home)
    run = subprocess.run
    monkeypatch.setattr(collectors.subprocess, "run", lambda argv, **kw: run(["sh", "-c", argv[-1]], cwd=server, **kw))
    live = collectors.collect_live_remote(ws)
    assert live["source"] == "live_readonly_ssh"
    assert live["consistency"] == "STREAK:1"


PASSED = ("fee_guard", {"ok": True, "series_checked": 14, "violations": []})
FAILED = ("fee_guard", {"ok": False, "series_checked": 14, "violations": [{"series_ticker": "KXSYNTH"}]})
CRASHED = ("fee_guard_error", "ConnectError('synthetic')")


def demo_with_fee_checks(tmp_path, events):
    path = tmp_path / "sbe_demo.sqlite"
    con = sqlite3.connect(path)
    con.executescript(DEMO_SCHEMA)
    for i in range(25):
        con.execute("INSERT INTO sbe_demo_reconcile VALUES (?,?,?,?,?,?,?,?,?)", (time.time() - i * 9000, 1, 1, 0, 0, 0, 250.0, 0.0, "og-1"))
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
  append(...kids) { this.kids.push(...kids.map((k) => (k instanceof Node ? k : Object.assign(new Node("#text"), { own: String(k) })))); }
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
  createTextNode: (text) => Object.assign(new Node("#text"), { own: text }),
  getElementById: (id) => byId.get(id) ?? byId.set(id, new Node("div")).get(id),
  addEventListener() {}, querySelector: () => null, querySelectorAll: () => [],
};
"""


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
    scenario = f"""
    let render;
    PM.registerView = (_name, view) => {{ render = view.render; }};
    {(JS_DIR / "views" / "fleet.js").read_text(encoding="utf-8")}
    PM.state.snapshot = {{ fleet: {{ sbe_live: {{ available: true, status: "running", risk_events: [{json.dumps(risk)}] }} }}, sbe_demo: {json.dumps(demo)} }};
    PM.state.fleetBot = "sbe_live";
    render();
    const badges = document.getElementById("fleet-real-risk-table").find((n) => String(n.className).includes("badge"));
    console.log(JSON.stringify([document.getElementById("fleet-sbe-demo").textContent, badges.map((b) => [b.textContent, b.className])]));
    """
    source = "\n".join([PAGE, (JS_DIR / "core.js").read_text(encoding="utf-8"), scenario])
    run = subprocess.run(["node", "-"], input=source, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    panel, badges = json.loads(run.stdout)
    assert fact in panel
    assert [b[0] for b in badges] == [badge_text]
    assert ("badge-bad" in badges[0][1]) is bad
