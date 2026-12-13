(() => {
  "use strict";

  const PM = window.PM;
  const {
    state,
    $,
    el,
    palette,
    withAlpha,
    fmtUsd,
    fmtSignedUsd,
    fmtPct,
    fmtNum,
    fmtDuration,
    toneCls,
    badge,
    explain,
    emptyState,
    dedupeSeries,
    filterByTimeframe,
    ensureChart,
    areaSeriesOptions,
    lineSeriesOptions,
    wireTimeframeSeg,
    syncSeg,
  } = PM;

  const MONEY_FORMAT = { type: "price", precision: 2, minMove: 0.01 };

  const SERVICE_NAMES = {
    "pmbot-live": {
      name: "Real-money bot",
      explain: "The bot that trades your real Kalshi account. It runs on a separate server.",
    },
    "pmbot-sbe-shadow": {
      name: "Shadow engine",
      explain: "Runs the practice strategies against Kalshi's live market data with simulated orders. No money.",
    },
    "pmbot-sbe-demo": {
      name: "Demo-exchange tester",
      explain: "Sends the shadow engine's orders to Kalshi's demo exchange, which uses fake money, to test real order handling.",
    },
    "pmbot-twin": {
      name: "Twin",
      explain: "Practice copy of the real-money bot at the same size, with simulated orders.",
    },
    "pmbot-paper": {
      name: "Paper bot",
      explain: "A simulated bot that trades pretend money.",
    },
    "pmbot-demo": {
      name: "Demo bot",
      explain: "Trades on Kalshi's demo exchange, with fake money.",
    },
    "pmbot-dashboard": {
      name: "This dashboard",
      explain: "Serves this page. It only reads the bots' records and never trades.",
    },
  };

  const SERVICE_STATES = {
    active: { words: "Running", dot: "dot-good" },
    trading: { words: "Trading", dot: "dot-good" },
    halted: { words: "Paused", dot: "dot-bad" },
    failed: { words: "Failed", dot: "dot-bad" },
    inactive: { words: "Stopped", dot: "dot-warn" },
    activating: { words: "Starting", dot: "dot-warn" },
    deactivating: { words: "Stopping", dot: "dot-warn" },
    reloading: { words: "Restarting", dot: "dot-warn" },
  };

  const num = (v) => (v == null || Number.isNaN(Number(v)) ? null : Number(v));

  const sinceDay = (ts) =>
    ts ? new Date(Number(ts) * 1000).toLocaleDateString("en-US", { month: "short", day: "numeric" }) : null;

  const withFocusKept = (host, build) => {
    const active = document.activeElement;
    const key = active && host.contains(active) ? active.dataset.focusKey : null;
    build();
    if (!key) return;
    const again = host.querySelector(`[data-focus-key="${key}"]`);
    if (again) again.focus({ preventScroll: true });
  };

  const labelWithExplain = (cls, text, explainText) => {
    const wrap = el("span", cls);
    wrap.append(el("span", null, text));
    if (explainText) wrap.append(explain(explainText, text));
    return wrap;
  };

  const renderCmdLegend = (id, items) => {
    const host = $(id);
    if (!host) return;
    host.textContent = "";
    for (const item of items) {
      const wrap = el("span", "leg-item");
      if (item.color) {
        const sw = el("span", item.dashed ? "leg-swatch cmd-swatch-dashed" : "leg-swatch");
        if (item.dashed) sw.style.borderTopColor = item.color;
        else sw.style.background = item.color;
        wrap.append(sw);
      }
      wrap.append(el("span", "leg-label", item.label));
      if (item.explain) wrap.append(explain(item.explain, item.label));
      wrap.append(el("span", `leg-val ${item.tone || ""}`.trim(), item.value));
      host.append(wrap);
    }
  };

  const showChartEmpty = (id, text) => {
    const host = $(id);
    if (!host || state.charts[id]) return;
    host.textContent = "";
    host.append(emptyState(text));
  };

  const statusLine = (dotCls, words, explainText) => {
    const line = el("div", "cmd-status");
    line.append(el("i", `dot ${dotCls}`), el("span", null, words));
    if (explainText) line.append(explain(explainText, words));
    return line;
  };

  const liveState = (live) => {
    const status = live.status || "unknown";
    if (status === "halted") return { key: "halted", words: "Trading paused", badgeKind: "bad", lit: "lit-bad", dot: "dot-bad" };
    if (status === "running") return { key: "trading", words: "Trading", badgeKind: "good", lit: "lit-good", dot: "dot-good dot-live" };
    return { key: status, words: `State: ${status}`, badgeKind: "neutral", lit: "", dot: "dot-dim" };
  };

  const moneyStat = (label, value, tone, explainText) => {
    const cell = el("div", "cmd-stat");
    cell.append(labelWithExplain("cmd-stat-label", label, explainText), el("div", `cmd-stat-val ${tone || ""}`.trim(), value));
    return cell;
  };

  const buildHero = (live) => {
    const st = liveState(live);
    const equity = num(live.equity);
    const putIn = num(live.initial_bankroll);
    const change = equity != null && putIn != null ? equity - putIn : null;
    const changePct = change != null && putIn ? (100 * change) / putIn : null;

    const hero = el("article", `lit cmd-hero ${st.lit}`.trim());
    const top = el("div", "cmd-hero-top");
    top.append(
      labelWithExplain(
        "cmd-hero-label",
        "Real-money account",
        "What the account is worth now: its cash plus the bets it holds at today's prices, for the bot's own Kalshi subaccount."
      ),
      badge(st.words, st.badgeKind)
    );

    const figure = el("div", "cmd-hero-val", fmtUsd(equity));
    const delta = el("div", "cmd-hero-delta");
    if (change != null) {
      const word = change < -0.005 ? "Down" : change > 0.005 ? "Up" : "Even";
      delta.append(
        el("span", toneCls(change), `${word} ${fmtUsd(Math.abs(change))}${changePct != null ? ` (${fmtPct(Math.abs(changePct))})` : ""}`),
        el("span", null, ` from the ${fmtUsd(putIn)} put in`)
      );
    }

    const stats = el("div", "cmd-hero-stats");
    stats.append(
      moneyStat("Put in", fmtUsd(putIn), "", "The money deposited into the bot's Kalshi subaccount at the start. No top-ups since."),
      moneyStat("Change", fmtSignedUsd(change), toneCls(change)),
      moneyStat("Cash", fmtUsd(live.cash), "", "Money sitting in the account, not in any bet or order.")
    );

    const note = el("div", "cmd-hero-note");
    note.append(el("i", `dot ${st.dot}`));
    const words = el("div", "cmd-hero-note-text");
    if (st.key === "halted") {
      words.append(el("span", "cmd-hero-note-lead", "Live trading is paused. "), el("span", null, live.halted_reason || "No reason was recorded."));
    } else if (st.key === "trading") {
      words.append(el("span", "cmd-hero-note-lead", "The bot is trading this account now."));
    } else {
      words.append(el("span", "cmd-hero-note-lead", `The real-money bot reports "${live.status || "unknown"}".`));
    }
    note.append(words);

    hero.append(top, figure, delta, stats, note);
    return hero;
  };

  const paidProgramsLine = (gates) => {
    const gate = (gates || []).find((g) => g && g.id === "lp_live_test");
    const m = gate && /(\d+)\/(\d+)\s*≥\$1 programs/.exec(gate.summary || "");
    return m ? `Kalshi paid ${m[1]} of the ${m[2]} reward programs that reached its $1 minimum.` : null;
  };

  const buildCredits = (live, gates) => {
    const paid = num(live.verified_credits_usd ?? live.credited_usd);
    const estimated = num(live.estimated_rewards);
    const awaiting = num(live.awaiting_credit_est_usd) || 0;
    const card = el("article", "cmd-tile");
    const top = el("div", "cmd-tile-top");
    top.append(
      labelWithExplain(
        "cmd-tile-label",
        "Rewards Kalshi has paid",
        "Kalshi pays liquidity rewards into the account after each reward program ends. This is money that actually landed, checked against the exchange, not an estimate."
      ),
      badge("Verified", "good")
    );
    const sub = el("div", "cmd-tile-sub");
    if (paid != null && estimated != null && awaiting <= 0.005) {
      const match = estimated > 0 ? Math.round((100 * paid) / estimated) : null;
      sub.append(
        el(
          "div",
          null,
          match === 100
            ? `Our own estimate was ${fmtUsd(estimated)}: an exact match.`
            : `Our own estimate was ${fmtUsd(estimated)}${match != null ? ` (Kalshi paid ${match}% of it)` : ""}.`
        )
      );
    } else if (awaiting > 0.005) {
      sub.append(el("div", null, `Another ${fmtUsd(awaiting)} is estimated from programs that just ended and isn't paid yet.`));
    }
    const programs = paidProgramsLine(gates);
    if (programs) sub.append(el("div", null, programs));
    card.append(top, el("div", "cmd-tile-val", fmtUsd(paid)), sub);
    return card;
  };

  const buildLiveNow = (live) => {
    const st = liveState(live);
    const card = el("article", "cmd-tile cmd-live-now");
    const top = el("div", "cmd-tile-top");
    const title = el("span", "cmd-tile-label");
    title.append(el("i", `dot ${st.dot}`), el("span", null, "Live right now"));
    const go = el("button", "cmd-link", "See orders");
    go.type = "button";
    go.dataset.focusKey = "orders-link";
    go.append(el("span", "cmd-arrow", "→"));
    go.addEventListener("click", () => PM.switchTab("orders"));
    top.append(title, go);

    const orders = num(live.resting_quotes_count) || 0;
    const closing = num(live.closing_offers_count) || 0;
    const held = num(live.open_positions_count) || 0;
    const grid = el("div", "cmd-live-grid");
    grid.append(
      moneyStat("Orders waiting", fmtNum(orders), "", "Real-money buy orders sitting on Kalshi's board, waiting for someone to sell to us."),
      moneyStat("Money tied up", fmtUsd(live.resting_at_risk), "", "What those waiting orders would spend if they all filled."),
      moneyStat("Bets held", fmtNum(held), "", "Contracts the account already owns, waiting for their markets to settle.")
    );

    const lines = el("div", "cmd-tile-sub");
    if (orders === 0 && st.key === "halted") lines.append(el("div", null, "No real-money orders are waiting while trading is paused."));
    else if (orders === 0) lines.append(el("div", null, "No real-money orders are waiting right now."));
    if (closing > 0) lines.append(el("div", null, `${fmtNum(closing)} of the waiting orders are offers to sell bets we hold.`));
    if (held > 0) {
      lines.append(
        el("div", null, `The ${fmtNum(held)} bet${held === 1 ? "" : "s"} held cost ${fmtUsd(live.open_cost)} and ${held === 1 ? "is" : "are"} worth ${fmtUsd(live.open_value)} now.`)
      );
    }
    card.append(top, grid, lines);
    return card;
  };

  const renderMoney = (snap) => {
    const live = (snap.fleet || {}).live || {};
    const host = $("cmd-money");
    withFocusKept(host, () => {
      host.textContent = "";
      const side = el("div", "cmd-money-side");
      side.append(buildCredits(live, snap.gates), buildLiveNow(live));
      host.append(buildHero(live), side);
    });
  };

  const factRow = (label, value, tone, explainText) => {
    const row = el("div", "cmd-fact");
    row.append(labelWithExplain("cmd-fact-label", label, explainText), el("span", `cmd-fact-val ${tone || ""}`.trim(), value));
    return row;
  };

  const goToFleetBot = (bot) => {
    state.fleetBot = bot;
    syncSeg("fleet-bot-seg", "bot", bot);
    PM.switchTab("fleet");
  };

  const buildPracticeCard = (spec) => {
    const card = el("article", "cmd-card");
    card.tabIndex = 0;
    card.setAttribute("role", "link");
    card.setAttribute("aria-label", `${spec.name}: open its tab`);
    card.dataset.focusKey = `card-${spec.key}`;

    const head = el("div", "cmd-card-head");
    const right = el("div", "cmd-card-tags");
    right.append(badge(spec.badge || "Practice", "sim"), el("span", "cmd-card-go", "→"));
    head.append(el("h3", "cmd-card-title", spec.name), right);

    const metric = el("div", "cmd-card-metric");
    metric.append(labelWithExplain("cmd-card-label", spec.label, spec.labelExplain), el("div", `cmd-card-val ${spec.tone || ""}`.trim(), spec.value));

    const facts = el("div", "cmd-facts");
    for (const f of spec.facts) facts.append(factRow(f.label, f.value, f.tone, f.explain));

    card.append(head, el("p", "cmd-card-what", spec.what), metric, facts, statusLine(spec.status.dot, spec.status.words, spec.status.explain));
    const open = () => spec.open();
    card.addEventListener("click", open);
    card.addEventListener("keydown", (ev) => {
      if (ev.target !== card) return;
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        open();
      }
    });
    return card;
  };

  const liquiditySpec = (e1) => {
    const net = num(e1.net_payable_only_est_usd);
    const dodged = num(e1.counterfactual_mtm_avoided_usd);
    const dodgedFact =
      dodged != null && dodged > 0.005
        ? {
            label: `Gains missed by pulling orders (${fmtNum(e1.counterfactual_saves_count || 0)})`,
            value: fmtUsd(dodged),
            explain: "What the orders our safety check pulled would have made if we had left them up. Estimate.",
          }
        : {
            label: `Losses dodged by pulling orders (${fmtNum(e1.counterfactual_saves_count || 0)})`,
            value: fmtUsd(Math.abs(dodged || 0)),
            explain: "Our safety check pulls an order when the market looks about to move against it. This is what those orders would have lost if we had left them up. Estimate.",
          };
    return {
      key: "engine1",
      name: "Liquidity rewards",
      what: "Keeps buy orders on Kalshi's board to earn the rewards Kalshi pays for them.",
      label: "Net after losses (estimate)",
      labelExplain:
        "Rewards from markets that reach Kalshi's $1 payout minimum, minus what we lost on practice orders that got filled. The rewards are our estimate; Kalshi doesn't pay practice orders.",
      value: fmtSignedUsd(net),
      tone: toneCls(net),
      facts: [
        {
          label: `Rewards that count (${fmtNum(e1.payable_markets_count || 0)} markets)`,
          value: fmtUsd(e1.payable_subtotal_est_usd),
          explain: `Kalshi only pays a market's rewards once they reach $1. ${fmtNum(e1.payable_markets_count || 0)} of the ${fmtNum(e1.total_markets_count || 0)} markets we quoted have. Estimate.`,
        },
        {
          label: `Lost on filled orders (${fmtNum(e1.real_fills_count || 0)})`,
          value: fmtSignedUsd(e1.real_fills_mtm_usd),
          tone: toneCls(e1.real_fills_mtm_usd),
          explain: "When a practice order fills, we mark it at today's price. This is how much those filled orders are down in total.",
        },
        dodgedFact,
      ],
      status:
        net != null && net > 0
          ? { dot: "dot-good", words: "Rewards are ahead of losses so far" }
          : { dot: "dot-bad", words: "Losses are ahead of rewards so far" },
      open: () => PM.switchTab("engine1"),
    };
  };

  const cryptoSpec = (cohort) => {
    const s = (cohort.shielded || {}).summary || {};
    const btc = ((cohort.shielded || {}).by_asset || {}).BTC || {};
    const since = sinceDay(cohort.min_ts);
    const proven = Boolean(s.statistically_positive);
    const roi = num(s.roi_pct);
    return {
      key: "engine3",
      name: "Crypto bets",
      what: "Hourly bets on where Bitcoin, Ether and Solana prices will land.",
      label: "Return on money bet",
      labelExplain: `Profit as a share of the money put into practice bets${since ? ` since ${since}` : ""}, counting one bet per market and assuming Kalshi charges no fee on orders that wait on the board.`,
      value: fmtPct(roi, true),
      tone: toneCls(roi),
      facts: [
        { label: "Bets won", value: `${fmtNum(s.wins || 0)} of ${fmtNum(s.trades || 0)} (${fmtPct(s.win_rate)})` },
        { label: "Bitcoin bets alone", value: fmtPct(btc.roi_pct, true), tone: toneCls(btc.roi_pct) },
        {
          label: "Likely true return",
          value: s.ci95_low_pct != null && s.ci95_high_pct != null ? `${fmtPct(s.ci95_low_pct, true)} to ${fmtPct(s.ci95_high_pct, true)}` : "--",
          explain: `The range the real return probably sits in (95% confidence), worked out from ${fmtNum(s.events || 0)} separate hourly events. Until the low end is above zero, the profit could still be luck.`,
        },
      ],
      status: proven
        ? { dot: "dot-good", words: "Proven above zero, 95% sure" }
        : { dot: "dot-lilac", words: "Not proven yet: still collecting" },
      open: () => PM.switchTab("engine3"),
    };
  };

  const weatherSpec = (e4) => {
    const acc = e4.accuracy || {};
    const dead = acc.dead || {};
    const fav = acc.favorite_maker || {};
    const cities = (e4.cities || []).length;
    return {
      key: "engine4",
      name: "Weather bets",
      what: "Calls on each city's daily high, from live weather-station readings.",
      label: "Weather calls right",
      labelExplain:
        "Practice calls on temperature ranges the day's station readings had already ruled out, scored once each market settled. No bets were placed.",
      value: `${fmtNum(dead.wins || 0)} of ${fmtNum(dead.settled || 0)}`,
      tone: "",
      facts: [
        { label: "Share right", value: fmtPct(dead.win_rate) },
        {
          label: "Strong-favourite orders right",
          value: `${fmtNum(fav.wins || 0)} of ${fmtNum(fav.settled || 0)}`,
          explain: "Practice buy orders at 85¢ or more on the side the readings make very likely, scored once each market settled.",
        },
      ],
      status: { dot: "dot-lilac", words: `${fmtNum(cities)} ${cities === 1 ? "city" : "cities"} tracked today` },
      open: () => PM.switchTab("engine4"),
    };
  };

  const quotesSpec = (e2) => {
    const readyForDemo = /demo/i.test(e2.readiness_stage || "");
    return {
      key: "engine2",
      name: "Quote requests",
      what: "Works out a price for other traders' multi-bet requests. Sends none yet.",
      label: "Requests we'd have answered",
      labelExplain: "Requests for a price on a bundle of bets that passed our checks, so we would have offered a price. Nothing was sent.",
      value: fmtNum(e2.dedup_quoted),
      tone: "",
      facts: [
        { label: "Requests looked at", value: fmtNum(e2.dedup_evaluated), explain: "Distinct requests from other traders, with repeats removed." },
        { label: "Share we'd answer", value: fmtPct(e2.quoteable_pct) },
        { label: "Bets bundled per request", value: e2.avg_legs != null ? `${Number(e2.avg_legs).toFixed(1)} on average` : "--" },
      ],
      status: readyForDemo
        ? {
            dot: "dot-lilac",
            words: "Not trading. Next: the demo exchange",
            explain: "It can't learn how often other traders accept its prices until it quotes for real, so the next step is Kalshi's demo exchange, with fake money.",
          }
        : { dot: "dot-lilac", words: "Not trading yet", explain: e2.readiness_stage || undefined },
      open: () => PM.switchTab("engine2"),
    };
  };

  const twinPauseWords = (reason) => {
    const m = /(\d+)%\s*below peak/i.exec(reason || "");
    if (m) return `Paused: fell over ${m[1]}% below its peak`;
    return "Paused";
  };

  const twinSpec = (twin) => {
    const equity = num(twin.equity);
    const putIn = num(twin.initial_bankroll);
    const change = equity != null && putIn != null ? equity - putIn : null;
    const halted = twin.status === "halted";
    const running = twin.status === "running";
    return {
      key: "twin",
      name: "Twin",
      what: "A practice copy of the real-money bot, at the same size, with simulated orders.",
      label: "Practice account worth",
      labelExplain: "What the twin's simulated account is worth now: its cash plus its practice bets at today's prices.",
      value: fmtUsd(equity),
      tone: "",
      facts: [
        { label: `Change from ${fmtUsd(putIn)}`, value: fmtSignedUsd(change), tone: toneCls(change) },
        {
          label: "Rewards earned (estimate)",
          value: fmtUsd(twin.estimated_rewards),
          explain: "Liquidity rewards the twin's practice orders would have earned. Our estimate; Kalshi doesn't pay practice orders.",
        },
        {
          label: "Would have been paid (estimate)",
          value: fmtUsd((twin.program_breakdown || {}).payable_ended),
          explain: "Of those rewards, the part from reward programs that have ended and reached Kalshi's $1 minimum, so Kalshi would have paid it.",
        },
      ],
      status: halted
        ? { dot: "dot-bad", words: twinPauseWords(twin.halted_reason), explain: twin.halted_reason ? `The twin's own safety stop: ${twin.halted_reason}` : undefined }
        : running
          ? { dot: "dot-good", words: "Running" }
          : { dot: "dot-dim", words: twin.status ? `State: ${twin.status}` : "State unknown" },
      open: () => goToFleetBot("twin"),
    };
  };

  const renderPractice = (snap) => {
    const sbe = snap.sbe || {};
    const cohorts = (sbe.engine3_crypto || {}).cohorts || {};
    const twin = (snap.fleet || {}).twin || {};
    const specs = [
      liquiditySpec(sbe.engine1_lip || {}),
      cryptoSpec(cohorts.post_queue_ahead || {}),
      weatherSpec(sbe.engine4_weather || {}),
      quotesSpec(sbe.engine2_rfq || {}),
      twinSpec(twin),
    ];
    const host = $("cmd-engine-cards");
    withFocusKept(host, () => {
      host.textContent = "";
      for (const spec of specs) host.append(buildPracticeCard(spec));
    });
  };

  const renderRewardsChart = (e1) => {
    const curve = filterByTimeframe(dedupeSeries(e1.curve || []), state.tf["cmd-e1"]);
    const pace = num(e1.pace_est_usd_day);
    const sub = $("cmd-e1-sub");
    if (sub) {
      sub.textContent = `Rewards pile up while our practice orders wait${pace != null ? `, about ${fmtUsd(pace)} a day` : ""}. When one fills and the price moves against it, we lose money. The green line is what's left.`;
    }
    if (!curve.length) {
      showChartEmpty("chart-cmd-e1", "No practice rewards recorded yet.");
      renderCmdLegend("leg-cmd-e1", []);
      return;
    }
    const c1 = ensureChart(
      "chart-cmd-e1",
      (chart) => ({
        acc: chart.addAreaSeries(areaSeriesOptions(palette.estimate, { priceFormat: MONEY_FORMAT })),
        net: chart.addLineSeries(lineSeriesOptions(palette.good, { priceFormat: MONEY_FORMAT })),
        mtm: chart.addLineSeries(lineSeriesOptions(palette.bad, { dashed: true, priceFormat: MONEY_FORMAT })),
      }),
      280
    );
    if (!c1) return;
    c1.series.acc.setData(curve.map((p) => ({ time: p.time, value: p.accrued_est })));
    c1.series.net.setData(curve.map((p) => ({ time: p.time, value: p.net_est })));
    c1.series.mtm.setData(curve.map((p) => ({ time: p.time, value: p.fill_mtm })));
    if (!c1.fitted) {
      c1.chart.timeScale().fitContent();
      c1.fitted = true;
    }
    const last = curve[curve.length - 1];
    renderCmdLegend("leg-cmd-e1", [
      {
        label: "Rewards earned (estimate)",
        value: fmtUsd(last.accrued_est),
        color: palette.estimate,
        explain: "Every reward our practice orders earned, including markets that never reach Kalshi's $1 payout minimum. Our estimate.",
      },
      {
        label: "Net, all markets (estimate)",
        value: fmtSignedUsd(last.net_est),
        tone: toneCls(last.net_est),
        color: palette.good,
        explain: "Rewards earned minus money lost on filled orders. It counts markets under $1 too, so it's higher than the net on the Liquidity rewards card, which counts only markets that get paid.",
      },
      {
        label: "Lost on filled orders",
        value: fmtSignedUsd(last.fill_mtm),
        tone: toneCls(last.fill_mtm),
        color: palette.bad,
        dashed: true,
        explain: "Running total of how much practice orders that filled are down, valued at the market price.",
      },
    ]);
  };

  const renderCryptoChart = (cohort) => {
    const kept = (cohort.shielded || {});
    const pulled = (cohort.ghost || {});
    const keptCurve = dedupeSeries(kept.pnl_curve || []);
    const pulledCurve = dedupeSeries(pulled.pnl_curve || []);
    const since = sinceDay(cohort.min_ts);
    const sub = $("cmd-e3-sub");
    if (sub) {
      sub.textContent = `Profit on settled practice bets${since ? ` since ${since}` : ""}, one bet per market, assuming no fee. The filter pulls a bet if the price turns against it before it fills.`;
    }
    if (!keptCurve.length && !pulledCurve.length) {
      showChartEmpty("chart-cmd-e3", "No settled practice bets yet.");
      renderCmdLegend("leg-cmd-e3", []);
      return;
    }
    const c3 = ensureChart(
      "chart-cmd-e3",
      (chart) => ({
        kept: chart.addAreaSeries(areaSeriesOptions(palette.good, { priceFormat: MONEY_FORMAT })),
        pulled: chart.addLineSeries(lineSeriesOptions(palette.bad, { dashed: true, priceFormat: MONEY_FORMAT })),
      }),
      280
    );
    if (!c3) return;
    if (keptCurve.length) c3.series.kept.setData(keptCurve);
    if (pulledCurve.length) c3.series.pulled.setData(pulledCurve);
    if (!c3.fitted) {
      c3.chart.timeScale().fitContent();
      c3.fitted = true;
    }
    const ks = kept.summary || {};
    const ps = pulled.summary || {};
    renderCmdLegend("leg-cmd-e3", [
      {
        label: "Bets we kept",
        value: `${fmtSignedUsd(ks.pnl_usd)} (${fmtPct(ks.roi_pct, true)})`,
        tone: toneCls(ks.pnl_usd),
        color: palette.good,
        explain: `Practice bets that stayed up past the safety filter and filled: ${fmtNum(ks.trades || 0)} settled, ${fmtNum(ks.wins || 0)} won. Profit, and profit as a share of money bet.`,
      },
      {
        label: "Bets the filter pulled, had we kept them",
        value: `${fmtSignedUsd(ps.pnl_usd)} (${fmtPct(ps.roi_pct, true)})`,
        tone: toneCls(ps.pnl_usd),
        color: palette.bad,
        dashed: true,
        explain: `What the ${fmtNum(ps.trades || 0)} bets the filter cancelled would have made if we had left them up. Below zero means the filter saved money.`,
      },
    ]);
  };

  const renderHealthChart = (pulse) => {
    const hb = pulse.heartbeat || {};
    const tel = dedupeSeries(pulse.telemetry_series || []);
    const msFormat = { type: "custom", minMove: 1, formatter: (v) => `${Math.round(v)} ms` };
    const rateColor = palette.sky;
    const delayColor = palette.orchid;
    if (!tel.length) {
      showChartEmpty("chart-cmd-wire", "No market data has arrived yet.");
    } else {
      const cw = ensureChart(
        "chart-cmd-wire",
        (chart) => {
          chart.applyOptions({ leftPriceScale: { visible: true } });
          return {
            eps: chart.addHistogramSeries({
              color: withAlpha(rateColor, 0.32),
              priceScaleId: "left",
              priceFormat: { type: "volume" },
              lastValueVisible: false,
              priceLineVisible: false,
            }),
            p50: chart.addLineSeries(lineSeriesOptions(delayColor, { priceScaleId: "right", priceFormat: msFormat })),
          };
        },
        240
      );
      if (cw) {
        cw.series.eps.setData(tel.map((p) => ({ time: p.time, value: p.events_per_sec })));
        cw.series.p50.setData(tel.filter((p) => p.wire_p50_ms != null).map((p) => ({ time: p.time, value: p.wire_p50_ms })));
        if (!cw.fitted) {
          cw.chart.timeScale().fitContent();
          cw.fitted = true;
        }
      }
    }
    const ms = (v) => (v != null ? `${Number(v).toFixed(1)} ms` : "--");
    renderCmdLegend("leg-cmd-wire", [
      { label: "Updates per second", value: fmtNum(Math.round(hb.events_per_sec || 0)), color: rateColor },
      {
        label: "Typical delay",
        value: ms(hb.wire_p50_ms),
        color: delayColor,
        explain: "Half of all updates reach the bot faster than this, measured from when Kalshi sent them.",
      },
      { label: "Slowest 5% take over", value: ms(hb.wire_p95_ms), explain: "One update in twenty takes longer than this to arrive." },
      { label: "Markets watched", value: fmtNum(hb.books_tracked || 0), explain: "Markets whose full order book the bot keeps live in memory." },
      {
        label: "Crypto price ticks",
        value: fmtNum(hb.cf_ticks || 0),
        explain: "Bitcoin, Ether and Solana index prices received from CF Benchmarks, five a second, for the crypto bets.",
      },
    ]);
  };

  const serviceRow = (svc) => {
    const known = SERVICE_NAMES[svc.key] || { name: svc.unit, explain: null };
    const st = SERVICE_STATES[svc.state] || { words: svc.state || "unknown", dot: "dot-dim" };
    const row = el("div", "cmd-svc");
    const name = el("div", "cmd-svc-name");
    const label = el("span", "cmd-svc-label", known.name);
    if (known.explain) label.dataset.explain = known.explain;
    name.append(el("i", `dot ${st.dot}`), label, el("span", "cmd-svc-unit mono", svc.unit));
    const meta = el("div", "cmd-svc-meta");
    const bits = [st.words];
    if (svc.detail) bits.push(svc.detail);
    if (svc.memory_mb != null) bits.push(`${Math.round(Number(svc.memory_mb))} MB`);
    if (svc.uptime_s != null) bits.push(`up ${fmtDuration(svc.uptime_s)}`);
    meta.textContent = bits.join(" · ");
    row.append(name, meta);
    return row;
  };

  const renderServices = (pulse, snap) => {
    const live = ((snap || {}).fleet || {}).live || {};
    const host = $("cmd-services");
    host.textContent = "";
    const liveRow = {
      key: "pmbot-live",
      unit: "pmbot-live (remote)",
      state: live.status === "halted" ? "halted" : live.status === "running" ? "trading" : live.status || "unknown",
      detail: live.consistency === "CONSISTENT" ? "records match Kalshi" : live.consistency ? `records check: ${live.consistency}` : null,
      memory_mb: null,
      uptime_s: live.uptime_hours ? live.uptime_hours * 3600 : null,
    };
    host.append(serviceRow(liveRow));
    for (const s of pulse.services || []) {
      host.append(serviceRow({ key: s.unit, unit: s.unit, state: s.active_state, memory_mb: s.memory_mb, uptime_s: s.uptime_s }));
    }

    const tape = pulse.tape || {};
    const tapeHost = $("cmd-tape");
    tapeHost.textContent = "";
    const head = el("div", "cmd-tape-head");
    head.append(
      labelWithExplain(
        "cmd-tape-label",
        "Saved market data",
        "The shadow engine records raw market data so strategies can be replayed later. It keeps up to the limit and deletes the oldest files to make room, so a full archive is normal."
      ),
      el("span", "cmd-tape-val", `${tape.total_gb ?? 0} of ${tape.quota_gb ?? 2} GB · ${fmtNum(tape.file_count || 0)} files`)
    );
    const meter = el("div", "meter");
    const fill = el("div", "meter-fill");
    const pct = num(tape.usage_pct) ?? (tape.quota_gb ? (100 * (tape.total_gb || 0)) / tape.quota_gb : 0);
    fill.style.width = `${Math.max(2, Math.min(100, pct))}%`;
    meter.append(fill);
    meter.setAttribute("role", "meter");
    meter.setAttribute("aria-valuemin", "0");
    meter.setAttribute("aria-valuemax", "100");
    meter.setAttribute("aria-valuenow", String(Math.round(pct)));
    meter.setAttribute("aria-label", "Saved market data, share of the limit used");
    tapeHost.append(head, meter);
  };

  const renderHealth = () => {
    const snap = state.snapshot;
    const pulse = state.pulse || (snap && snap.pulse);
    if (!pulse) return;
    renderHealthChart(pulse);
    renderServices(pulse, snap);
  };

  const renderCommand = () => {
    const snap = state.snapshot;
    if (!snap) return;
    const sbe = snap.sbe || {};
    renderMoney(snap);
    renderPractice(snap);
    renderRewardsChart(sbe.engine1_lip || {});
    renderCryptoChart(((sbe.engine3_crypto || {}).cohorts || {}).post_adverse_only || {});
    renderHealth();
  };

  const wireCommand = () => {
    wireTimeframeSeg("cmd-e1", "chart-cmd-e1", () => PM.renderActiveTab());
  };

  PM.registerView("command", { render: renderCommand, onPulse: renderHealth, wire: wireCommand });
})();
