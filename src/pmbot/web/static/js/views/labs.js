(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtTs, fmtNum, fmtUsd, fmtPct, badge, explain, emptyState, buildTable, syncSeg } = PM;

  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const SUMMARY_CHARS = 220;
  const LOG_LINES = 80;
  const STICK_TO_BOTTOM_PX = 24;

  const STATUS_WORDS = {
    PASS: ["Passed", "good"],
    COLLECTING: ["Collecting data", "estimate"],
    RUNNING: ["Running", "estimate"],
    READY_TO_BUILD: ["Ready to build", "neutral"],
    PARTIAL_HALTED: ["Partly passed, halted", "bad"],
    PAUSED: ["Paused", "neutral"],
    LOCKED: ["Locked", "neutral"],
    LIVE: ["Running with real money", "good"],
    HALTED: ["Halted", "bad"],
    CHECK: ["Needs a check", "warn"],
  };

  const TAG_WORDS = {
    experiment: "Experiment",
    repair: "Fix",
    milestone: "Milestone",
    checkin: "Check-in",
  };

  const LOG_SOURCE_WORDS = {
    sbe_live: "Real",
    sbe: "Shadow",
    twin: "Twin",
    paper: "Paper",
    demo: "Demo",
  };

  const LOG_LEVEL_WORDS = {
    info: "Info",
    warn: "Note",
    error: "Error",
  };

  const hoursRun = (g) => {
    const m = /^([\d.]+)h \/ (\d+)h/.exec(g.summary || "");
    return m ? { ran: Number(m[1]), need: Number(m[2]) } : null;
  };

  const runProgress = (g) => {
    const h = hoursRun(g);
    if (!h) return { text: g.status === "READY_TO_BUILD" ? "Not started" : "Its records can't be read right now", past: false };
    return { text: `Ran ${fmtNum(h.ran)} of the ${fmtNum(h.need)} hours needed`, past: h.ran > h.need };
  };

  const GATES = {
    sbe_shadow_48h: {
      name: "Real-time engines: practice run",
      what: "Checks that the newer, faster engines would have made money on live market data, without placing any orders.",
      stage: () => "The newer, faster engines on live data, with no money",
      progress: runProgress,
    },
    sbe_demo_exec: {
      name: "Real-time engines: demo exchange",
      what: "Checks that the real-time engine places, cancels and keeps track of orders correctly on Kalshi's test exchange.",
      stage: () => "The last test before real money. Fake money.",
      progress: runProgress,
    },
    lp_live_test: {
      name: "Liquidity rewards: $100 real-money test",
      what: "Checked that Kalshi really pays the liquidity rewards the bot estimates, using $100 of real money.",
      stage: (g) => {
        const m = /Ended ([^)]+)/.exec(g.stage || "");
        return `The old version, which checked prices every 5 minutes${m ? `. Ended ${m[1]}.` : ""}`;
      },
      progress: (g) => ({ text: Number(g.progress_pct) >= 100 ? "Test finished" : `${fmtPct(g.progress_pct)} done`, past: false }),
    },
    gate1: {
      name: "Gate 1: orders work correctly",
      what: "Checked that the bot handles orders safely: no doubled or lost orders, a working emergency stop, and records that match the exchange.",
      stage: () => "The old order system, tested on Kalshi's demo exchange",
      progress: (g) => ({ text: Number(g.progress_pct) >= 100 ? "Test finished" : `${fmtPct(g.progress_pct)} done`, past: false }),
    },
    gate0: {
      name: "Gate 0: does the AI forecast beat the market?",
      what: "Checks whether blending an AI forecast with the market price predicts how events end better than the market price alone.",
      stage: (g) => g.stage || "",
      progress: (g) => {
        const m = /^(\d+) \/ (\d+) resolved events/.exec(g.summary || "");
        return { text: m ? `${fmtNum(m[1])} of ${fmtNum(m[2])} events finished` : `${fmtPct(g.progress_pct)} of the events needed`, past: false };
      },
    },
    gate2_3: {
      name: "Gates 2 and 3: real money at scale",
      what: "Trading real money at a larger size, and the rule for growing it, once the earlier tests pass.",
      stage: (g) => {
        const times = /(\d+)x Quarterly/i.exec(g.stage || "");
        const growth = `grow at most ${times ? `${times[1]}×` : "a set amount"} each quarter`;
        const live = g.live;
        if (live && live.initial_bankroll != null) {
          const since = live.started_ts ? new Date(Number(live.started_ts) * 1000) : null;
          const day = since ? ` since ${MONTHS[since.getMonth()]} ${since.getDate()}` : "";
          return `Trading real money${day}, starting with ${fmtUsd(live.initial_bankroll)}. The stake can ${growth}.`;
        }
        const amount = /\$(\d[\d,]*)/.exec(g.stage || "");
        if (!amount) return g.stage || "";
        return `$${amount[1]} to start, then ${growth}`;
      },
      progress: (g) => {
        const live = g.live;
        if (live) return { text: `${fmtNum(live.fills)} of the ${fmtNum(live.min_fills)} real-money fills needed`, past: false };
        return { text: Number(g.progress_pct) > 0 ? `${fmtPct(g.progress_pct)} done` : "Not started", past: false };
      },
    },
  };

  const CRITERIA_WORDS = {
    "≥48h live production SBE shadow soak": "Ran 48 hours or more on live market data",
    "Engine 1 ≥$1 payable rewards exceed real fill MTM": "Liquidity rewards: rewards that reach the $1 payout beat what filled orders lost",
    "Engine 3 event-bootstrap 95% CI strictly > 0% (post-upgrade)": "Crypto bets: profitable with 95% confidence, since the upgrade",
    "Engine 3 event-bootstrap 95% CI strictly > 0% (strict queue-ahead)": "Crypto bets: profitable with 95% confidence, counting our place in line strictly",
    "AsyncKalshiExecutor V2, order_groups & maker-fee guard active": "New order system running, with its group cancel and fee guard",
    "Engine 1 + 3 + logit unwind live on Kalshi Demo (≥10 fills)": "Liquidity and crypto strategies trading on the demo exchange, with 10 or more fills",
    "≥48h continuous SBE Demo execution soak": "Ran 48 hours straight on the demo exchange",
    "REST-vs-WS parity 0-drift in every check of the last ≥48h (≥20 checks)": "Our records matched the exchange's in every check for the last 48 hours or more (at least 20 checks)",
    "Kalshi credits ≥50% of bot estimate (measured: 100%)": "Kalshi paid at least half of what the bot estimated (it paid 100%)",
    "Credited rewards withdrawable as real USD cash": "Rewards arrived as real cash that can be withdrawn",
    "Credited rewards exceed legacy REST fill losses": "Rewards paid beat what filled orders lost",
    "No duplicate or orphaned orders across restarts": "No doubled or lost orders when the bot restarts",
    "Kill switch & order-lease lapse verified": "Emergency stop works, and orders lapse on their own if the bot goes quiet",
    "Ledger fills reconcile with exchange (404 race fixed c4d9691)": "The bot's record of fills matches the exchange's",
    "Blended Brier beats market in confirmation half (95% CI < 0)": "The AI blend predicts better than the market price on the later half of events, with 95% confidence",
    "Simulated profit positive without single best event": "Simulated profit stays positive even without its single best event",
    "SBE Demo Execution Gate passed": "The demo exchange test has passed",
    "SBE live bot trading real money": "The real-money bot is launched and trading",
    "100+ live fills across 50+ events profitable after fees": "100 or more real-money fills across 50 or more events, profitable after fees",
    "AsyncKalshiExecutor V2 & SBE shield unit-tested": "New order system and safety shield pass their tests",
    "Engine 1 + 3 (BTC/ETH) live on Kalshi Demo": "Liquidity and crypto (BTC, ETH) strategies running on the demo exchange",
    "Engine 2 RFQ acceptance rate measured on Demo": "How often quote requests get accepted, measured on the demo exchange",
    "Ledger vs Demo consistency across forced restarts": "Records match the demo exchange across forced restarts",
  };

  const criterionWords = (label) => {
    const text = String(label || "");
    if (CRITERIA_WORDS[text]) return CRITERIA_WORDS[text];
    const events = /^Reach (\d+) resolved independent events$/.exec(text);
    if (events) return `Forecasts checked on ${fmtNum(events[1])} finished, unrelated events`;
    if (/explicit live launch approval$/i.test(text)) return "Your explicit go-ahead to launch";
    return text;
  };

  const num = (s) => (s == null || s === "None" ? null : Number(s));

  const SUMMARIES = {
    sbe_shadow_48h: (s) => {
      const m = /^([\d.]+)h \/ (\d+)h soak · E1 net ≥\$1: \$(-?[\d.]+) est\. · E3 strict QA: ([+-]?[\d.]+)% CI \[(-?[\d.]+|None), (-?[\d.]+|None)\]%$/.exec(s);
      if (!m) return null;
      const net = Number(m[3]);
      const lo = num(m[5]);
      const hi = num(m[6]);
      const range =
        lo == null || hi == null
          ? "There's no confidence range yet."
          : lo > 0
            ? `Its 95% range, ${lo}% to ${hi}%, stays above zero.`
            : `But its 95% range, ${lo}% to ${hi}%, still dips below zero, so it isn't proven yet.`;
      return `Liquidity rewards came out ${fmtUsd(Math.abs(net))} ${net >= 0 ? "ahead of" : "behind"} what filled orders lost (estimate). Crypto bets returned ${m[4]}% with the strict queue model. ${range}`;
    },
    sbe_demo_exec: (s) => {
      const m = /^([\d.]+)h \/ (\d+)h Demo soak · (\d+) Demo fills · RTT ([\d.-]+)ms place \/ ([\d.-]+)ms cancel · (\d+) reconcile checks \(latest drift (\d+), none for ([\d.]+)h\)$/.exec(s);
      if (!m) return null;
      const ms = (v) => (v === "-" ? "an unknown time" : `${fmtNum(Math.round(Number(v)))} ms`);
      const checks = Number(m[6]);
      const records = !checks
        ? "Its records haven't been checked against the exchange yet."
        : `Records were checked against the exchange ${fmtNum(checks)} ${checks === 1 ? "time" : "times"}; ${
            Number(m[7]) ? `the latest check found ${fmtNum(m[7])} ${m[7] === "1" ? "mismatch" : "mismatches"}` : `no mismatch in the last ${m[8]} hours`
          }.`;
      return `${fmtNum(m[3])} of its orders filled on the demo exchange. Placing an order took ${ms(m[4])} on average and cancelling ${ms(m[5])}. ${records}`;
    },
    lp_live_test: (s) => {
      const m = /(?:\$([\d.]+) VERIFIED vs \$([\d.]+) est\., )?(\d+)\/(\d+) ≥\$1 programs/.exec(s);
      if (!m) return null;
      const halted = /HALTED/.test(s) ? " That bot stays halted." : "";
      const paid = m[1] ? `${fmtUsd(Number(m[1]))} against the bot's estimate of ${fmtUsd(Number(m[2]))}` : "the rewards it owed";
      return `Kalshi paid ${paid}, across ${m[3]} of ${m[4]} reward programs that reached $1, as cash that can be withdrawn. But the old version checked prices only every 5 minutes, so other traders filled its orders just before prices moved against it.${halted}`;
    },
    gate1: (s) => {
      const m = /^(\d+)\/(\d+) execution drills passed; demo running ([\d.]+)h, status (\S+), 0-margin closing offers verified\.$/.exec(s);
      if (!m) return null;
      const records = m[4] === "CONSISTENT" ? "its records match the exchange" : "its records don't match the exchange right now";
      const demo =
        m[4] === "unknown"
          ? "The demo bot's records aren't available, so they can't be compared with the exchange's."
          : `The demo bot has run ${fmtNum(m[3])} hours and ${records}.`;
      return `Passed ${m[1]} of ${m[2]} order-handling drills. ${demo} Offers to sell contracts it holds work without tying up extra money.`;
    },
    gate0: (s) => {
      const m = /^(\d+) \/ (\d+) resolved events · Market Brier ([\d.]+|None) vs Blend ([\d.]+|None) · Price baseline (\d+) mkts \(([-\d.e]+|None)\)$/.exec(s);
      if (!m) return null;
      const market = num(m[3]);
      const blend = num(m[4]);
      const scores =
        market == null || blend == null
          ? "No finished forecasts to score yet."
          : `Forecast error, lower is better: market price ${m[3]}, AI blend ${m[4]}. ${blend < market ? "So far the blend is ahead." : "So far the market price is ahead."}`;
      return m[6] === "None" ? scores : `${scores} A price-only baseline over ${fmtNum(m[5])} markets differs from the market by ${m[6]}.`;
    },
    gate2_3: (s, g) => {
      const m = /Max ([\d.]+)% drawdown halt; at most (\d+)x\/quarter scaling/.exec(s);
      if (!m) return null;
      const drop = Number(m[1]);
      const rules = `it stops itself after a ${Number.isInteger(drop) ? drop : m[1]}% drop from its high and grows at most ${m[2]}× a quarter`;
      const fills = /^(\d+) \/ (\d+) live fills/.exec(s);
      if (fills) {
        const events = g.live && g.live.min_events != null ? `${fmtNum(g.live.min_events)} or more events` : "enough separate events";
        return `It has had ${fmtNum(fills[1])} real-money ${fills[1] === "1" ? "fill" : "fills"} so far. To pass, it needs ${fmtNum(fills[2])} or more across ${events}, profitable after fees. Meanwhile ${rules}.`;
      }
      return `Waits for the demo exchange test to pass and your explicit go-ahead. Once running, ${rules}.`;
    },
  };

  const BRIER_HELP =
    "Forecast error here is the Brier score: the average squared gap between a forecast and what happened. 0 is perfect; guessing 50% every time scores 0.25.";

  const keepScroll = (host, fill) => {
    const top = host.scrollTop;
    fill();
    host.scrollTop = top;
  };

  const checkIcon = (met) => {
    const icon = el("span", `labs-check ${met ? "met" : "open"}`);
    icon.setAttribute("aria-hidden", "true");
    if (met) {
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 12 12");
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", "M2.5 6.2 5 8.6 9.5 3.6");
      svg.append(path);
      icon.append(svg);
    }
    return icon;
  };

  const gateCard = (g) => {
    const meta = GATES[g.id] || { name: g.name, what: "", stage: () => g.stage, progress: (x) => ({ text: `${fmtPct(x.progress_pct)} done`, past: false }) };
    const card = el("article", "labs-gate");

    const head = el("div", "labs-gate-head");
    const title = el("h3", "labs-gate-name");
    const words = meta.name.split(" ");
    const lastWord = words.pop();
    const tail = el("span", "labs-nowrap", lastWord);
    tail.append(explain(`${meta.what ? `${meta.what} ` : ""}Its name in the bot's records: ${g.name}.`, meta.name));
    title.append(document.createTextNode(words.length ? `${words.join(" ")} ` : ""), tail);
    const [word, kind] = STATUS_WORDS[g.status] || [
      String(g.status || "unknown").replace(/_/g, " ").toLowerCase(),
      String(g.status || "").includes("HALT") ? "bad" : "neutral",
    ];
    head.append(title, badge(word, kind));
    card.append(head, el("p", "labs-gate-stage", meta.stage(g)));

    const criteria = g.criteria || [];
    const met = criteria.filter((c) => c.met).length;
    const progress = meta.progress(g);
    const meterHead = el("div", "labs-meter-head");
    meterHead.append(el("span", null, progress.text), el("span", "labs-meter-count", `${met} of ${criteria.length} checks passed`));
    const meter = el("div", "meter");
    const fill = el("div", `meter-fill${progress.past ? " past" : ""}`);
    fill.style.width = `${Math.max(Number(g.progress_pct) > 0 ? 2 : 0, Math.min(100, Number(g.progress_pct) || 0))}%`;
    meter.append(fill);
    const meterWrap = el("div", "labs-meter");
    meterWrap.append(meterHead, meter);
    card.append(meterWrap);

    const list = el("ul", "labs-checklist");
    for (const c of criteria) {
      const li = el("li", c.met ? "met" : "open");
      li.append(checkIcon(c.met), el("span", "labs-check-text", criterionWords(c.label)));
      li.prepend(el("span", "labs-visually-hidden", c.met ? "Passed: " : "Not yet: "));
      list.append(li);
    }
    card.append(list);

    const plain = SUMMARIES[g.id] ? SUMMARIES[g.id](g.summary || "", g) : null;
    const note = el("p", "labs-gate-note");
    note.append(document.createTextNode(plain || g.summary || ""));
    if (g.id === "gate0" && plain) note.append(document.createTextNode(" "), explain(BRIER_HELP, "Forecast error"));
    card.append(note);
    return card;
  };

  const renderGates = (gates) => {
    const host = $("labs-gates-grid");
    host.textContent = "";
    if (!gates.length) {
      host.append(emptyState("No tests found in the bot's records."));
      return;
    }
    for (const g of gates) host.append(gateCard(g));
  };

  const plainWhen = (when) => {
    const m = /^(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})\s+(\w+)$/.exec(String(when || ""));
    if (!m) return when || "";
    const h = Number(m[4]);
    const clock = `${h % 12 || 12}:${m[5]} ${h < 12 ? "AM" : "PM"}`;
    return `${MONTHS[Number(m[2]) - 1]} ${Number(m[3])}, ${m[1]} · ${clock} ${m[6]}`;
  };

  const clip = (text) => (text.length > SUMMARY_CHARS ? `${text.slice(0, SUMMARY_CHARS).trimEnd()}…` : text);

  const renderTimeline = (experiments) => {
    const host = $("labs-timeline");
    keepScroll(host, () => {
      host.textContent = "";
      const items = experiments.filter((e) => state.expTag === "all" || e.tag === state.expTag);
      if (!items.length) {
        host.append(emptyState("Nothing in this category yet."));
        return;
      }
      for (const e of items) {
        const item = el("article", "labs-entry");
        const top = el("div", "labs-entry-top");
        top.append(el("span", "labs-entry-when", plainWhen(e.when)), badge(TAG_WORDS[e.tag] || e.tag, "neutral"));
        item.append(top, el("h3", "labs-entry-title", String(e.title || "").replace(/`/g, "")));
        if (e.highlights && e.highlights.length) {
          const ul = el("ul", "labs-entry-notes");
          for (const h of e.highlights) ul.append(el("li", null, clip(String(h))));
          item.append(ul);
        }
        host.append(item);
      }
    });
  };

  const renderTape = (tape) => {
    const host = $("labs-tape-box");
    host.textContent = "";
    if (!tape || !tape.exists) {
      host.append(emptyState("No recordings on disk."));
      return;
    }
    const used = Number(tape.usage_pct || 0);
    const head = el("div", "labs-meter-head");
    head.append(
      el("span", "labs-tape-used", `${fmtNum(tape.total_gb)} GB of ${fmtNum(tape.quota_gb)} GB used`),
      el("span", "labs-meter-count", fmtPct(used))
    );
    const meter = el("div", "meter");
    const fill = el("div", "meter-fill");
    fill.style.width = `${Math.max(2, Math.min(100, used))}%`;
    meter.append(fill);
    const facts = el("div", "labs-tape-facts");
    const span = tape.oldest_ts && tape.newest_ts ? (Number(tape.newest_ts) - Number(tape.oldest_ts)) / 3600 : null;
    facts.append(
      el(
        "p",
        null,
        `${fmtNum(tape.file_count)} files covering ${fmtTs(tape.oldest_ts)} to ${fmtTs(tape.newest_ts)}${span != null ? ` (about ${span.toFixed(1)} hours)` : ""}.`
      ),
      el("p", null, "Full is normal: the oldest recordings are deleted to make room for new ones.")
    );
    const wrap = el("div", "labs-meter");
    wrap.append(head, meter);
    host.append(wrap, facts);
  };

  const sizeWords = (mb) => (Number(mb) > 0 ? `${fmtNum(mb)} MB` : "Under 0.01 MB");

  const renderResearch = (research) => {
    const host = $("labs-research-table");
    host.textContent = "";
    const files = research.files || [];
    const table = buildTable(
      [{ label: "File" }, { label: "Size", num: true }, { label: "Updated", num: true }],
      files.map((f) => [{ text: f.name, cls: "mono" }, sizeWords(f.size_mb), fmtTs(f.mtime)]),
      "No research files found."
    );
    if (table.tagName === "TABLE") table.classList.add("table-dense");
    host.append(table);
  };

  const monthWords = (ym) => {
    const m = /^(\d{4})-(\d{2})$/.exec(String(ym || ""));
    return m ? `${MONTHS[Number(m[2]) - 1]} ${m[1]}` : ym || "--";
  };

  const secondsWords = (s) => {
    const n = Number(s);
    if (!Number.isFinite(n)) return "--";
    if (n >= 60 && n % 60 === 0) return `${n / 60} min`;
    return `${fmtNum(n)} s`;
  };

  const renderSample = (research) => {
    const host = $("labs-sample-table");
    host.textContent = "";
    const rows = Array.isArray(research.trades_sample_meta) ? research.trades_sample_meta : [];
    const total = rows.reduce((sum, r) => sum + Number(r.trades || 0), 0);
    $("labs-sample-sub").textContent =
      "Short random windows of every trade on Kalshi, taken from each month. It shows how much busier the exchange has become." +
      (rows.length ? ` ${fmtNum(total)} trades across ${rows.length} months.` : "");
    const table = buildTable(
      [
        { label: "Month" },
        {
          label: "Trades a second",
          num: true,
          explain: "An estimate for the whole exchange that month, from a dozen quick one-minute probes taken before sampling.",
        },
        { label: "Trades sampled", num: true },
        { label: "Windows", num: true, explain: "How many short random stretches of time were captured that month." },
        { label: "Each window", num: true },
      ],
      rows.map((r) => [
        monthWords(r.month),
        r.est_trades_per_sec != null ? Number(r.est_trades_per_sec).toFixed(2) : "--",
        fmtNum(r.trades),
        fmtNum(r.windows),
        secondsWords(r.window_seconds),
      ]),
      "No trade sample found."
    );
    if (table.tagName === "TABLE") table.classList.add("table-dense");
    host.append(table);
  };

  const renderLabs = () => {
    const snap = state.snapshot;
    if (!snap) return;
    const pulse = state.pulse || snap.pulse;
    renderGates(snap.gates || []);
    renderTimeline(snap.experiments || []);
    renderTape(pulse && pulse.tape);
    const research = snap.research || {};
    keepScroll($("labs-research-table"), () => renderResearch(research));
    keepScroll($("labs-sample-table"), () => renderSample(research));
    renderLogConsole();
  };

  const renderLogConsole = () => {
    const pulse = state.pulse || (state.snapshot && state.snapshot.pulse);
    const host = $("labs-log-console");
    if (!host || !pulse) return;
    const firstFill = !host.dataset.filled;
    const nearBottom = host.scrollHeight - host.scrollTop - host.clientHeight < STICK_TO_BOTTOM_PX;
    const top = host.scrollTop;
    const logs = (pulse.logs || []).filter((l) => state.logSrc === "all" || l.source === state.logSrc);
    host.textContent = "";
    host.dataset.filled = "1";
    if (!logs.length) {
      host.append(el("div", "labs-log-empty", "No lines from this bot right now."));
      return;
    }
    const sources = [...new Set(logs.map((l) => l.source))];
    const linesEach = Math.floor(LOG_LINES / sources.length);
    for (const l of sources.flatMap((source) => logs.filter((line) => line.source === source).slice(-linesEach))) {
      const row = el("div", "log-line labs-log-line");
      row.append(
        el("span", "log-src", LOG_SOURCE_WORDS[l.source] || l.source),
        el("span", `labs-log-level ${l.level || "info"}`, LOG_LEVEL_WORDS[l.level] || l.level || ""),
        el("span", "log-txt", l.text)
      );
      host.append(row);
    }
    host.scrollTop = firstFill || nearBottom ? host.scrollHeight : top;
  };

  const wireLabs = () => {
    for (const btn of document.querySelectorAll("#labs-exp-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.expTag = btn.dataset.tag;
        syncSeg("labs-exp-filter", "tag", state.expTag);
        $("labs-timeline").scrollTop = 0;
        renderLabs();
      });
    }

    for (const btn of document.querySelectorAll("#labs-log-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.logSrc = btn.dataset.src;
        syncSeg("labs-log-filter", "src", state.logSrc);
        delete $("labs-log-console").dataset.filled;
        renderLogConsole();
      });
    }
  };

  PM.registerView("labs", { render: renderLabs, onPulse: renderLogConsole, wire: wireLabs });
})();
