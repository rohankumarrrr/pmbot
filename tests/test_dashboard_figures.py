from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import time

import pytest

from pmbot import portfolio
from pmbot.ledger.db import Ledger
from pmbot.sbe_shadow import SCHEMA_SQL
from pmbot.web import collectors
from pmbot.web.server import STATIC_DIR
from test_dashboard_says_when_checks_fail import JS_DIR, PAGE, gate, page_after_rendering
from test_web_dashboard import _build_synthetic_workspace

HOUR = 3600.0
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def text_of(*ids):
    return f"""{json.dumps(ids)}.map((id) => document.getElementById(id).textContent).join(" ")"""


def test_a_market_that_settles_is_noticed_while_new_tickers_keep_arriving():
    now = 0.0

    def fetch(tickers):
        return {t: {"ticker": t, "result": "yes" if t == "SETTLES-AT-60S" and now >= 60 else ""} for t in tickers}

    cache = collectors.MarketMetaCache(fetcher=fetch, last_refresh_ts=-HOUR)
    tickers = ["SETTLES-AT-60S"]
    while now <= 600:
        if now % 240 == 0:
            tickers.append(f"NEW-{now:.0f}")
        meta = cache.resolve(tickers, now_ts=now)
        now += 15
    assert meta["SETTLES-AT-60S"]["result"] == "yes"


LOG_FILES = {"sbe_live": "sbe_live.log", "sbe": "sbe_shadow.log", "twin": "twin.log", "paper": "bot.log", "demo": "demo.log"}


@needs_node
def test_every_bot_has_lines_in_the_log_panel_when_all_logs_are_busy(tmp_path):
    for source, name in LOG_FILES.items():
        (tmp_path / name).write_text("".join(f"{source} line {i}\n" for i in range(50)), encoding="utf-8")
    snapshot = {"pulse": {"logs": collectors.collect_log_tail(tmp_path)}}
    shown = page_after_rendering("labs", snapshot, """["all", "sbe_live", "sbe", "twin", "paper", "demo"].map((source) => {
        PM.state.logSrc = source;
        render();
        return document.getElementById("labs-log-console").kids.map((line) => line.kids[2].textContent);
    })""")
    newest = {source: [f"{source} line {i}" for i in range(15, 50)] for source in LOG_FILES}
    assert shown[0] == [line for source in LOG_FILES for line in newest[source][-16:]]
    assert shown[1:] == list(newest.values())


def test_the_log_panel_has_a_button_for_every_log_the_server_sends(tmp_path):
    for name in LOG_FILES.values():
        (tmp_path / name).write_text("a line\n", encoding="utf-8")
    sent = {line["source"] for line in collectors.collect_log_tail(tmp_path)}
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert set(re.findall(r'data-src="(\w+)"', page)) == {"all", *sent}


ACTIVE, SCALAR_VALUE_NOT_IN_YET = {"status": "active"}, {"status": "finalized", "result": "scalar"}


@pytest.mark.parametrize("books, market, worth", [
    pytest.param([(0.14, 0.16)], ACTIVE, 15.0, id="tight book"),
    pytest.param([(0.14, 0.16), (0.10, 0.73)], ACTIVE, 15.0, id="newest book is thin"),
    pytest.param([(0.45, 0.55)], ACTIVE, 50.0, id="book exactly 10c wide"),
    pytest.param([(0.10, 0.73)], ACTIVE, 8.0, id="never a tight book"),
    pytest.param([(0.14, 0.16)], SCALAR_VALUE_NOT_IN_YET, 15.0, id="settled at a value not in yet"),
    pytest.param([(0.14, 0.16)], {"status": "determined", "result": "yes"}, 100.0, id="won, not paid yet"),
])
def test_a_position_is_worth_the_same_on_the_page_as_in_the_bots_account_value(tmp_path, books, market, worth):
    ws = _build_synthetic_workspace(tmp_path)
    ledger = Ledger(ws / "data" / "ledger.sqlite")
    ledger.insert("markets", {"ticker": "SYNTH", "event_ticker": "SYNTH-EV", "title": "Synthetic?", **market})
    ledger.insert("orders", {"client_order_id": "pm-1", "decision_id": "d-1", "ticker": "SYNTH", "side": "yes", "price": 0.08,
                             "contracts": 100, "mode": "shadow", "status": "filled", "created_ts": 1})
    ledger.insert("fills", {"id": "f-1", "client_order_id": "pm-1", "ticker": "SYNTH", "side": "yes", "price": 0.08,
                            "contracts": 100, "fee": 0.0, "ts": 2, "simulated": 1})
    for ts, (bid, ask) in enumerate(books):
        ledger.insert("snapshots", {"ticker": "SYNTH", "ts": ts, "yes_bid": bid, "yes_ask": ask})

    [held] = portfolio.account(ledger, "shadow", 1000.0).open_positions
    bots_value, bots_priced = portfolio.position_value(ledger, held)
    page = collectors.collect_bot_ledger("paper", ws / "config" / "settings.yaml", root_dir=ws, provenance="PAPER_SIM")
    [shown] = page["open_positions"]
    assert (shown["value"], shown["priced"]) == (pytest.approx(bots_value), bots_priced)
    assert page["open_value"] == pytest.approx(worth)


def text_colour(classes):
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    winner = (0, None)
    for href in re.findall(r'rel="stylesheet" href="/static/([^"]+)"', page):
        css = re.sub(r"/\*.*?\*/", "", (STATIC_DIR / href).read_text(encoding="utf-8"), flags=re.S)
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            colour = re.search(r"(?:^|;)\s*color:\s*([^;]+)", body)
            for selector in selectors.split(","):
                needed = selector.strip().split(".")[1:]
                if colour and re.fullmatch(r"(\.[\w-]+)+", selector.strip()) and set(needed) <= set(classes.split()):
                    winner = max(winner, (len(needed), colour[1].strip()), key=lambda w: (w[0], w is not winner))
    return winner[1]


@pytest.mark.parametrize("figure", ["kpi-val", "ord-stat-val", "ord-stat-sub", "e3-range-roi"])
def test_gains_and_losses_have_their_colours(figure):
    assert text_colour(f"{figure} up") == "var(--good)"
    assert text_colour(f"{figure} dn") == "var(--error-text)"
    assert text_colour(figure) not in ("var(--good)", "var(--error-text)", None)


def top_bar_after(snapshot, wanted):
    source = "\n".join([
        PAGE,
        "Node.prototype.closest = function () { return (this.chip ??= Object.assign(new Node('button'), { dataset: { explain: 'A live price.' } })); };",
        "global.addEventListener = () => {}; global.setInterval = () => {}; global.requestAnimationFrame = () => 0; global.cancelAnimationFrame = () => {};",
        "global.EventSource = class { addEventListener() {} close() {} };",
        f"global.fetch = async () => ({{ ok: true, status: 200, json: async () => ({json.dumps(snapshot)}) }});",
        "let start; document.addEventListener = (name, fn) => { if (name === 'DOMContentLoaded') start = fn; };",
        (JS_DIR / "core.js").read_text(encoding="utf-8"),
        (JS_DIR / "main.js").read_text(encoding="utf-8"),
        f"start().then(() => console.log(JSON.stringify({wanted})));",
    ])
    run = subprocess.run(["node", "-"], input=source, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout)


NOW = 1_800_000_000.0


def pulse_with_feed_from(seconds_ago):
    ts = NOW - seconds_ago
    return {"ts": NOW, "heartbeat": {"ts": ts, "events_per_sec": 2100.4, "wire_p50_ms": 21.6},
            "cf_latest": {"BRTI": {"index_id": "BRTI", "price": 50123.45, "ts": ts}}}


@needs_node
@pytest.mark.parametrize("seconds_ago, feed, tooltip, dimmed", [
    (70, "2,100 updates/s 22 ms delay", "A live price.", False),
    (4 * HOUR, "No updates for 4h 0m delay unknown", "Last price before updates stopped, 4h 0m ago. Opens Crypto bets.", True),
])
def test_the_top_bar_does_not_pass_off_old_prices_as_current(seconds_ago, feed, tooltip, dimmed):
    shown = top_bar_after({"pulse": pulse_with_feed_from(seconds_ago)}, f"""[
        {text_of("wire-eps", "wire-p50")},
        document.getElementById("tick-BRTI").textContent,
        document.getElementById("tick-BRTI").closest().dataset.explain,
        "old" in document.getElementById("tick-BRTI").closest().dataset,
    ]""")
    assert shown == [feed, "$50,123.45", tooltip, dimmed]


@needs_node
@pytest.mark.parametrize("seconds_ago, label, dot", [(70, "Now", "dot dot-good dot-live"), (4 * HOUR, "4h 0m ago", "dot dot-dim")])
def test_crypto_bets_says_how_old_an_old_price_is(seconds_ago, label, dot):
    snapshot = {"pulse": pulse_with_feed_from(seconds_ago), "sbe": {}}
    shown = page_after_rendering("engine3", snapshot, f"""[{text_of("e3-live-label", "e3-live-px")}, document.getElementById("e3-live-dot").className]""")
    assert shown == [f"{label} $50,123.45", dot]
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="e3-live-label"' in page and 'id="e3-live-dot"' in page


def real_bot(**changes):
    return {"id": "sbe_live", "available": True, "status": "running", "last_update_ts": time.time() - 30, "equity": 245.5,
            "resting_quotes_count": 0, "closing_offers_count": 0, "fills_total": 0, **changes}


def snapshot_with_real_bot(bot, service="active"):
    return {"pulse": {"ts": time.time(), "services": [{"unit": "pmbot-sbe-live", "active_state": service}]}, "fleet": {"sbe_live": bot}}


OUT_OF_DATE = "The figures above may be out of date"


@needs_node
@pytest.mark.parametrize("service, status, words, out_of_date", [
    ("active", "running", "Trading", False),
    ("unknown", "running", "Trading", False),
    ("unknown", "stale", "Not updating", True),
    ("activating", "running", "Program restarting", False),
    ("activating", "stale", "Program restarting", True),
    ("inactive", "running", "Program stopped", False),
])
def test_overview_only_reports_a_restart_or_old_records_it_knows_about(service, status, words, out_of_date):
    page = page_after_rendering("command", snapshot_with_real_bot(real_bot(status=status), service), text_of("cmd-money"))
    assert words in page
    assert ("Program restarting" in page) is (words == "Program restarting")
    assert (OUT_OF_DATE in page) is out_of_date


@needs_node
@pytest.mark.parametrize("service, state", [("active", "trading"), ("unknown", "trading"), ("activating", "stale"), ("inactive", "halted")])
def test_the_top_bar_trusts_the_bots_records_when_its_program_cannot_be_checked(service, state):
    snapshot = snapshot_with_real_bot(real_bot(), service)
    assert top_bar_after(snapshot, 'document.getElementById("fpill-real").dataset.state') == state


@needs_node
@pytest.mark.parametrize("offers, waiting", [(0, "Orders waiting 5 Money in"), (1, "Orders waiting 5 Plus 1 offer to sell"), (2, "Orders waiting 5 Plus 2 offers to sell")])
def test_overview_counts_offers_to_sell_beside_the_orders_waiting(offers, waiting):
    page = page_after_rendering("command", snapshot_with_real_bot(real_bot(resting_quotes_count=5, closing_offers_count=offers)), text_of("cmd-money"))
    assert waiting in page


@needs_node
@pytest.mark.parametrize("fills, words", [(0, "None of its orders has filled yet."), (1, "1 fill so far, for $9.00."), (3, "3 fills so far, for $9.00.")])
def test_overview_calls_fills_fills(fills, words):
    page = page_after_rendering("command", snapshot_with_real_bot(real_bot(fills_total=fills, fill_notional=9.0)), text_of("cmd-money"))
    assert words in page
    assert "orders have filled" not in page and "order has filled" not in page


@needs_node
@pytest.mark.parametrize("sbe, words", [
    ({"available": False}, "No results yet"),
    ({"engine1_lip": {"net_payable_only_est_usd": 0.0, "real_fills_count": 0}}, "No results yet"),
    ({"engine1_lip": {"net_payable_only_est_usd": 3.0}}, "Rewards are ahead of losses so far"),
    ({"engine1_lip": {"net_payable_only_est_usd": -3.0}}, "Losses are ahead of rewards so far"),
])
def test_the_liquidity_card_names_a_leader_only_when_there_is_one(sbe, words):
    page = page_after_rendering("command", {"sbe": sbe}, text_of("cmd-engine-cards"))
    assert [w for w in ("No results yet", "Rewards are ahead", "Losses are ahead") if w in page] == [words.split(" of ")[0]]
    assert words in page


def shadow_db(tmp_path, heartbeats=(), orders=()):
    path = tmp_path / "sbe_shadow.sqlite"
    con = sqlite3.connect(path)
    con.executescript(SCHEMA_SQL)
    for ts, events, per_second, seen in heartbeats:
        con.execute(f"INSERT INTO sbe_heartbeats VALUES ({','.join('?' * 17)})",
                    (ts, events, per_second, 20.0, 50.0, 1, 1, 0.0, 0, 0, "{}", seen, seen // 2, seen // 10, 0, 0, 0))
    for i, (placed, closing) in enumerate(orders):
        con.execute("INSERT INTO sbe_lp_quotes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"cid-{i}", f"SYNTH-{i}", "SYNTH", "yes", 0.15, 50.0, closing, 5.0, 10.0, placed, None, "resting", None))
    con.commit()
    con.close()
    return path


def shadow_engines(path, tmp_path):
    return collectors.collect_sbe_engines(path, tmp_path / "tape", collectors.MarketMetaCache(fetcher=lambda tickers: {}))


@needs_node
def test_practice_orders_beyond_the_thirty_listed_are_still_counted(tmp_path):
    orders = [(NOW + i, closing) for i, closing in enumerate([1] * 4 + [0] * 36)]
    snapshot = {"sbe": shadow_engines(shadow_db(tmp_path, orders=orders), tmp_path)}
    e1 = snapshot["sbe"]["engine1_lip"]
    assert len(e1["active_quotes"]) == 30
    totals = page_after_rendering("engine1", snapshot, text_of("e1-quote-totals"))
    assert "Orders waiting 40" in totals and "$270.00" in totals and "$1,800.00" in totals
    assert "The newest 30 are listed below." in totals

    tiles, detail = page_after_rendering("orders", snapshot, """(() => {
        const page = document.getElementById("view-orders");
        page.contains = () => true;
        page.addEventListener = (_name, fn) => (page.click = fn);
        wire();
        page.click({ target: { closest: (which) => (which === "[data-acct]" ? { dataset: { acct: "shadow" } } : null) } });
        return ["ord-accounts", "ord-detail"].map((id) => document.getElementById(id).textContent);
    })()""")
    assert "36  orders waiting $270.00  in if filled" in tiles
    assert "Orders waiting 36 Plus 4 offers to sell" in detail
    assert "For the 30 orders listed, of 36" in detail
    assert "Showing 30 of 36 orders" in detail


def test_practice_orders_left_by_an_earlier_run_are_not_counted(tmp_path):
    restarted = NOW - 600
    heartbeats = [(restarted - 60, 9_000_000, 2000.0, 500_000), (NOW, 1_200_000, 2000.0, 300)]
    orders = [(restarted - 3 * HOUR, 0), (restarted - 30, 0), (restarted + 30, 0), (NOW - 5, 1)]
    e1 = shadow_engines(shadow_db(tmp_path, heartbeats, orders), tmp_path)["engine1_lip"]
    assert (e1["active_buys_count"], e1["active_offers_count"]) == (1, 1)


def test_practice_orders_waiting_for_days_in_one_run_are_counted(tmp_path):
    heartbeats = [(NOW, 3 * 86400 * 2000, 2000.0, 300)]
    e1 = shadow_engines(shadow_db(tmp_path, heartbeats, [(NOW - 2 * 86400, 0), (NOW, 0)]), tmp_path)["engine1_lip"]
    assert e1["active_buys_count"] == 2


def test_requests_seen_start_again_when_the_practice_engine_restarts(tmp_path):
    before = [(NOW - 60 * i, 9_000_000, 2000.0, 500_000 - i) for i in range(10, 20)]
    after = [(NOW - 60 * i, 1_200_000, 2000.0, 50 * (5 - i)) for i in range(5)]
    e2 = shadow_engines(shadow_db(tmp_path, before + after), tmp_path)["engine2_rfq"]
    assert (e2["session_seen"], e2["session_independent"], e2["session_quoted"]) == (250, 125, 25)


def test_no_requests_are_seen_before_the_first_heartbeat(tmp_path):
    e2 = shadow_engines(shadow_db(tmp_path), tmp_path)["engine2_rfq"]
    assert (e2["session_seen"], e2["session_independent"], e2["session_quoted"]) == (0, 0, 0)


@needs_node
@pytest.mark.parametrize("median, cushion", [(-0.4, "-0.4¢"), (0.6, "0.6¢"), (None, "--")])
def test_a_winner_who_paid_over_our_fair_value_has_a_negative_cushion(median, cushion):
    outcomes = {"checked": 3, "traded": 1, "would_win": 0, "median_winner_margin_cents": median, "median_our_margin_cents": 4.0}
    page = page_after_rendering("engine2", {"sbe": {"engine2_rfq": {"outcomes": {"after_filter": outcomes}}}}, text_of("e2-outcomes"))
    assert f"Winner's cushion {cushion} Engine 2's cushion 4¢" in page
    assert f"typically {cushion.removeprefix('-') if median else cushion} from fair" in page


@needs_node
@pytest.mark.parametrize("placed_minutes_ago, in_table, on_card", [(0, "55m 0s", "closes in 55m 0s"), (25, "30m 0s", "closes in 30m 0s"), (175, "Closed", "market closed")])
def test_a_crypto_orders_time_left_counts_down(placed_minutes_ago, in_table, on_card):
    order = {"ts": NOW - 60 * placed_minutes_ago, "ticker": "KXBTCD-SYNTH-T50000", "tau_min": 55.0, "status": "resting", "side": "yes"}
    row, cards = page_after_rendering("engine3", {"sbe": {"engine3_crypto": {"recent_signals": [order]}}}, f"""(() => {{
        Date.now = () => {NOW * 1000};
        render();
        const table = document.getElementById("e3-signals-table");
        return [table.find((n) => n.tag === "td")[4].textContent, table.find((n) => n.className === "e3-card-foot")[0].textContent];
    }})()""")
    assert row == in_table
    assert cards.endswith(on_card)


@needs_node
def test_a_live_bot_whose_orders_are_only_counted_is_not_said_to_have_none():
    live = {"id": "live", "available": True, "status": "running", "halted_reason": None, "resting_quotes_count": 7, "open_positions_count": 0}
    page = page_after_rendering("fleet", {"fleet": {"live": live}}, text_of("fleet-callout", "fleet-kpis", "fleet-rest-table"), "live")
    assert "7 orders to buy" in page
    assert "7 orders waiting. Line-by-line detail isn't available from this bot right now." in page
    assert "No orders" not in page and "halted" not in page


@needs_node
def test_crypto_orders_are_named_in_every_strategy_list():
    order = {"ticker": "SYNTH", "title": "Synthetic?", "engine": "cry", "side": "yes", "price": 0.4, "contracts": 10, "at_risk": 4.0, "placed_ts": 1}
    bot = real_bot(orders_by_engine={"cry": 3}, orders_by_status={"resting": 3}, resting_quotes=[order], resting_quotes_count=1)
    snapshot = {**snapshot_with_real_bot(bot), "sbe_demo": {"available": True, "orders_by_engine": {"cry": 2}}}
    for view, ids in (("fleet", ("fleet-real-orders", "fleet-real-rest-table", "fleet-sbe-demo")), ("command", ("cmd-money",)), ("orders", ("ord-detail",))):
        for part in page_after_rendering(view, snapshot, f"{json.dumps(ids)}.map((id) => document.getElementById(id).textContent)", "sbe_live"):
            assert "Crypto" in part
            assert not re.search(r"\bcry\b", part)


@needs_node
@pytest.mark.parametrize("demo, status, progress", [
    ({"available": False, "note": "SBE Demo Gate DB not found"}, "Ready to build", "Not started"),
    ({"available": False, "error": "OperationalError('synthetic')"}, "Needs a check", "Its records can't be read right now"),
])
def test_a_demo_test_with_no_records_claims_no_run_time(tmp_path, demo, status, progress):
    snapshot = collectors.collect_gates_and_research(tmp_path, {}, {}, sbe_demo=demo)
    assert gate(snapshot, "sbe_demo_exec")["progress_pct"] == 0.0
    page = page_after_rendering("labs", snapshot, text_of("labs-gates-grid"))
    card = page[page.index("Real-time engines: demo") : page.index("Liquidity rewards: $100")]
    assert status in card and progress in card
    assert "Run time" not in card


@needs_node
@pytest.mark.parametrize("demo_bot, sentence", [
    ({"available": False}, "The demo bot's records aren't available, so they can't be compared with the exchange's."),
    ({"uptime_hours": 30.5, "consistency": "STREAK:1"}, "The demo bot has run 30.5 hours and its records don't match the exchange right now."),
    ({"uptime_hours": 30.5, "consistency": "CONSISTENT"}, "The demo bot has run 30.5 hours and its records match the exchange."),
])
def test_gate_1_reports_a_mismatch_only_after_a_comparison(tmp_path, demo_bot, sentence):
    snapshot = collectors.collect_gates_and_research(tmp_path, {}, {"demo": demo_bot})
    page = page_after_rendering("labs", snapshot, text_of("labs-gates-grid"))
    assert f"order-handling drills. {sentence} Offers to sell" in page


BASELINE_ONLY = {"brier_market": None, "brier_blend": None, "baseline_resolved": 12, "baseline_diff": -0.0021}
BOTH = {**BASELINE_ONLY, "brier_market": 0.21, "brier_blend": 0.19}


@needs_node
@pytest.mark.parametrize("forecaster, sentence", [
    (None, "No finished forecasts to score yet."),
    (BASELINE_ONLY, "No finished forecasts to score yet. A price-only baseline over 12 markets differs from the market by -0.0021."),
    ({**BOTH, "baseline_diff": None}, "Forecast error, lower is better: market price 0.21, AI blend 0.19. So far the blend is ahead."),
    (BOTH, "So far the blend is ahead. A price-only baseline over 12 markets differs from the market by -0.0021."),
])
def test_gate_0_never_prints_none_as_a_forecast_error(tmp_path, forecaster, sentence):
    snapshot = collectors.collect_gates_and_research(tmp_path, {}, {"paper": {"forecaster": forecaster}})
    page = page_after_rendering("labs", snapshot, text_of("labs-gates-grid"))
    assert sentence in page
    assert "None" not in page
    assert ("price-only baseline" in page) is ("price-only baseline" in sentence)
