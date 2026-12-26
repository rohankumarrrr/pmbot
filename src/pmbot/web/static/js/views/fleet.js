(() => {
  "use strict";

  const PM = window.PM;
  const ENGINE_WORDS = PM.engineWords;
  const {
    state,
    $,
    el,
    palette,
    withAlpha,
    fmtUsd,
    fmtSignedUsd,
    fmtCents,
    fmtPct,
    fmtNum,
    fmtTs,
    toneCls,
    badge,
    statusChip: plainStatusChip,
    explain,
    term,
    emptyState,
    dedupeSeries,
    ensureChart,
    renderLegend,
    makeKpi,
    buildTable,
    areaSeriesOptions,
    lineSeriesOptions,
    plainHalt,
  } = PM;

  const LINE_DOTTED = 1;
  const LEDGER_BOTS = ["live", "twin", "demo", "paper"];
  const REAL_BOT = "sbe_live";

  const OLD_BOT_NOTE = "Some of its cash was moved out to fund the new real-money bot, so its value isn't its trading result.";

  const RETIRED_LIVE = {
    name: "Old real-money bot",
    title: "Old real-money bot",
    meaning: () => "The bot that traded real money before this one. It no longer trades.",
    retired: true,
  };

  const BOTS = {
    sbe_live: {
      name: "Real money",
      title: "Real-money bot",
      meaning: () => "The bot trading your money now, on its own Kalshi subaccount.",
      real: true,
    },
    live: {
      name: "Real money",
      title: "Real-money bot",
      meaning: () => "The only bot that trades your money, on Kalshi.",
      real: true,
    },
    twin: {
      name: "Twin",
      title: "Twin",
      meaning: () => "Practice. A copy of the old real-money bot at its size, with simulated fills.",
    },
    demo: {
      name: "Demo exchange",
      title: "Demo exchange bot",
      meaning: () => "Practice. Trades on Kalshi's test exchange with fake money.",
    },
    paper: {
      name: "Paper",
      title: "Paper bot",
      meaning: (b) => `Practice. Fully simulated, starting from a practice ${fmtUsd(b.initial_bankroll, 0)}.`,
    },
  };

  const STATUS_WORDS = {
    running: { word: "Running", dot: "dot-good" },
    halted: { word: "Halted", dot: "dot-bad" },
    stale: { word: "Not updating", dot: "dot-warn" },
  };

  const CANCEL_WORDS = {
    reference_moved: "Price moved, so the order moved",
    yield_below_fill_cost: "Reward no longer worth the risk",
    price_moving: "Price swinging too much",
    cannot_reach_payout: "Couldn't reach the $1 payout in time",
    too_active: "Market too busy",
    would_cross: "Would have traded instantly",
    side_below_target: "Stopped qualifying for rewards",
    program_or_market_gone: "Reward program or market ended",
    offers_switched_off: "Selling what we hold was switched off",
    position_gone: "Contracts it was selling are gone",
    bid_too_cheap: "Price below our minimum",
    position_held: "We already hold this market",
    category_excluded: "Category switched off",
    family_paused: "Market group switched off",
    other_exchange_shard: "No cash on that part of the exchange",
    maker_fee_series: "Market charges a fee on fills",
    closes_too_soon: "Market closes too soon",
    program_ending: "Reward program about to end",
  };

  const RISK_WORDS = {
    halt: ["Stopped trading", "bad"],
    resume: ["Started again", "good"],
    setting_changed: ["Setting changed", "neutral"],
    cycle_error: ["A step hit an error", "neutral"],
    forecast_error: ["Forecast failed", "neutral"],
    cancelled_by_exchange: ["Exchange cancelled orders", "neutral"],
    order_rejected: ["Exchange refused an order", "neutral"],
    order_submit_error: ["Order couldn't be sent", "neutral"],
    consistency_warning: ["Records didn't match", "bad"],
    offer_refused: ["Sell offer refused", "neutral"],
    lease_renew_failed: ["Orders left to expire", "neutral"],
    cancel_all: ["All orders cancelled", "neutral"],
    order_group_trigger_failed: ["Group cancel failed", "bad"],
  };

  const FEE_CHECK_WORDS = {
    passed: "Passing: no order would pay a fee",
    failed: "Failed: some market series it trades now charge a fee, so its crypto and weather orders are paused",
    not_checked: "Not known: the latest check hasn't finished",
  };

  const DEMO_STATUS_WORDS = {
    resting: "Waiting on the board",
    filled: "Filled",
    cancelled: "Cancelled",
    expired: "Lapsed",
    closed_on_exchange: "Closed by the exchange",
    unanswered: "Sent, no answer yet",
    never_booked: "Never reached the exchange",
  };

  const DEMO_ENGINE_WORDS = {
    lip: "Liquidity rewards",
    cls: "Offers to sell what it holds",
    wth: "Weather bets",
    cry: "Crypto bets",
  };

  const REAL_STATUS_WORDS = {
    resting: "Waiting on the board",
    filled: "Filled",
    executed: "Filled",
    cancelled: "Taken down",
    expired: "Lapsed",
    closed_on_exchange: "Gone from Kalshi at a check",
    unanswered: "Sent, no answer yet",
    never_booked: "Never reached Kalshi",
  };

  const REAL_CANCEL_WORDS = {
    ref_moved: "The price that earns the reward moved, so the order followed it",
    share_zero: "It stopped earning any reward at its price",
    family_contagion: "A related market moved, so its group came down",
    queue_drained: "Orders ahead of it vanished, a sign of a big trade",
    below_price_min: "Price fell below the bot's minimum",
    would_cross: "It would have traded instantly",
    side_below_target: "It stopped qualifying for rewards",
    shutdown: "The bot was stopping",
    reconcile_sync: "Gone from Kalshi's list at a check",
  };

  const REAL_EVENT_WORDS = {
    fee_guard: ["Fee check", "neutral"],
    fee_guard_error: ["Fee check didn't finish", "bad"],
    risk_halt: ["Stopped trading", "bad"],
    order_rejected: ["Exchange refused an order", "neutral"],
    lease_renew_failed: ["Order left to lapse", "neutral"],
    lease_loop_error: ["Renewing orders hit an error", "neutral"],
    reconcile_error: ["Check against Kalshi failed", "bad"],
    rest_fill_sync: ["Fill found at a check", "neutral"],
    cancel_error: ["Taking an order down failed", "bad"],
    order_group_update: ["Order group changed", "neutral"],
    main_ws_error: ["Data feed error", "neutral"],
    main_ws_unsubscribed: ["Data feed dropped, reconnecting", "neutral"],
    feeds_ws_error: ["Price feed error", "neutral"],
    feeds_ws_unsubscribed: ["Price feed dropped, reconnecting", "neutral"],
  };

  const DEMO_FILL_SOURCE_WORDS = {
    rest_reconcile: "found by checking the exchange",
    sbe_fill: "seen live on the data feed",
  };

  const humanize = (code) => String(code || "").replace(/_/g, " ").trim() || "Unknown";

  const cancelWords = (reason) =>
    String(reason || "")
      .split(",")
      .map((part) => CANCEL_WORDS[part.trim()] || humanize(part.trim()))
      .join(" + ");

  const changeFrom = (now, start) => {
    if (now == null || start == null) return null;
    const diff = Number(now) - Number(start);
    if (Math.abs(diff) < 0.005) return { text: "no change", tone: "" };
    const pct = Number(start) ? ` (${fmtPct((100 * diff) / Number(start), true)})` : "";
    return { text: `${diff > 0 ? "up" : "down"} ${fmtUsd(Math.abs(diff))}${pct}`, tone: diff > 0 ? "up" : "dn" };
  };

  const realNow = (fleet) => Boolean(fleet.sbe_live && fleet.sbe_live.available !== false);

  const botOrder = (fleet) => (realNow(fleet) ? [REAL_BOT, ...LEDGER_BOTS] : LEDGER_BOTS);

  const metaFor = (id, fleet) => (id === "live" && realNow(fleet) ? RETIRED_LIVE : BOTS[id]);

  const dayOf = (ts) => (ts ? new Date(Number(ts) * 1000).toLocaleDateString("en-US", { month: "short", day: "numeric" }) : null);

  const startedLine = (host, bot, meta) => {
    host.textContent = "";
    if (bot.initial_bankroll == null) return;
    if (meta && meta.retired) {
      host.append(document.createTextNode(`Put in ${fmtUsd(bot.initial_bankroll)} · its value isn't its trading result`));
      return;
    }
    const since = dayOf(bot.started_ts);
    host.append(document.createTextNode(`Started with ${fmtUsd(bot.initial_bankroll)}${since ? ` on ${since}` : ""}`));
    const change = changeFrom(bot.equity, bot.initial_bankroll);
    if (change) {
      host.append(document.createTextNode(" · "));
      host.append(el("span", change.tone, change.text));
    }
  };

  const statusChip = (bot, meta) => {
    const info =
      bot.available === false
        ? { word: "No data", dot: "dot-dim" }
        : meta.retired
          ? { word: "Retired", dot: "dot-dim" }
          : meta.real && bot.status === "running"
            ? { word: "Trading", dot: "dot-good dot-live" }
            : STATUS_WORDS[bot.status] || { word: humanize(bot.status), dot: "dot-dim" };
    return plainStatusChip(info.word, info.dot);
  };

  const days = (hours) => (hours == null ? null : Number(hours) / 24);

  const marketCell = (title, ticker) => {
    const wrap = el("div", "fleet-market");
    const name = title && title !== ticker ? title : null;
    if (name) wrap.append(el("span", "fleet-market-title", name));
    wrap.append(el("span", "fleet-market-ticker mono", ticker));
    return { node: wrap, cls: "wrap-cell" };
  };

  const sideBadge = (side) => badge(side === "yes" ? "Yes" : side === "no" ? "No" : humanize(side), "neutral");

  const stackOnPhone = (table, mainCol) => {
    if (table.tagName !== "TABLE") return table;
    table.classList.add("table-dense", "fleet-stackable");
    const labels = Array.from(table.querySelectorAll("thead th")).map((th) => {
      const label = th.querySelector(".term-label");
      return (label ? label.textContent : th.textContent).trim();
    });
    for (const tr of table.querySelectorAll("tbody tr")) {
      Array.from(tr.children).forEach((td, i) => {
        td.dataset.label = labels[i] || "";
        if (i === mainCol) td.classList.add("fleet-cell-main");
      });
    }
    return table;
  };

  const renderPicker = (fleet) => {
    const host = $("fleet-cards");
    const focused = host.contains(document.activeElement) ? document.activeElement.dataset.bot : null;
    host.textContent = "";
    for (const id of botOrder(fleet)) {
      const bot = fleet[id] || {};
      const meta = metaFor(id, fleet);
      const selected = state.fleetBot === id;
      const card = el("button", `fleet-pick fleet-pick-${id}${meta.real ? " fleet-pick-real" : ""}${meta.retired ? " fleet-pick-retired" : ""}${selected ? " selected" : ""}`);
      card.type = "button";
      card.dataset.bot = id;
      card.setAttribute("aria-pressed", selected ? "true" : "false");
      if (meta.retired) card.dataset.explain = `${meta.meaning(bot)} ${OLD_BOT_NOTE}`;
      if (meta.real) card.classList.add("lit");
      if (meta.real && bot.status === "running") card.classList.add("lit-good");
      if (meta.real && bot.status === "halted") card.classList.add("lit-bad");
      const head = el("span", "fleet-pick-head");
      head.append(el("span", "fleet-pick-name", meta.name), statusChip(bot, meta));
      const value = el("span", "fleet-pick-value", bot.available === false ? "--" : fmtUsd(bot.equity));
      const sub = el("span", "fleet-pick-sub");
      startedLine(sub, bot, meta);
      card.append(head, el("span", "fleet-pick-meaning", meta.meaning(bot)), value, sub);
      card.addEventListener("click", () => {
        if (state.fleetBot === id) return;
        state.fleetBot = id;
        renderFleet();
      });
      host.append(card);
      if (focused === id) card.focus();
    }
  };

  const renderSelectedHead = (id, bot, meta) => {
    $("fleet-sel-title").textContent = meta.title;
    const bits = [meta.meaning(bot)];
    if (id === REAL_BOT) {
      const since = dayOf(bot.started_ts);
      if (bot.initial_bankroll != null) bits.push(`Started with ${fmtUsd(bot.initial_bankroll)}${since ? ` on ${since}` : ""}.`);
      if (bot.last_update_ts) bits.push(`Last check ${fmtTs(bot.last_update_ts)}.`);
    } else if (!meta.retired) {
      if (bot.uptime_hours) bits.push(`Running for ${days(bot.uptime_hours).toFixed(1)} days.`);
      if (bot.last_cycle_ts) bits.push(`Last trading step ${fmtTs(bot.last_cycle_ts)}.`);
    }
    if ((id === REAL_BOT || id === "live" || id === "demo") && bot.consistency) {
      bits.push(bot.consistency === "CONSISTENT" ? "Its records match the exchange." : "Its records don't match the exchange.");
    }
    $("fleet-sel-sub").textContent = bits.join(" ");

    const badgeHost = $("fleet-selected-badges");
    badgeHost.textContent = "";
    badgeHost.append(meta.real || meta.retired ? statusChip(bot, meta) : badge("Practice", "sim"));

    const slot = $("fleet-callout");
    slot.textContent = "";
    if (meta.retired) {
      const box = el("div", "callout callout-info");
      const words = el("div", "fleet-callout-words");
      words.append(el("p", "fleet-callout-lead", `This bot is retired: it's halted and no longer trades. ${OLD_BOT_NOTE}`));
      if (bot.halted_reason) words.append(el("p", "fleet-callout-note", `Its last note: ${bot.halted_reason}`));
      box.append(words);
      slot.append(box);
    } else if (bot.status === "halted" || bot.halted_reason) {
      const box = el("div", "callout callout-bad");
      const words = el("div", "fleet-callout-words");
      const lead = meta.real ? "Real-money trading is halted." : `The ${meta.name.toLowerCase()} bot is halted.`;
      const plain = plainHalt(bot.halted_reason);
      words.append(el("p", "fleet-callout-lead", plain ? `${lead} ${plain}` : lead));
      if (bot.halted_reason) words.append(el("p", "fleet-callout-note", `The bot's own note: ${bot.halted_reason}`));
      box.append(words);
      slot.append(box);
    } else if (bot.status === "stale") {
      const box = el("div", "callout callout-warn");
      box.append(
        el(
          "div",
          "fleet-callout-words",
          id === REAL_BOT ? "This bot's records haven't updated in over 5 minutes, so these figures may be out of date." : "This bot hasn't finished a trading step in over 30 minutes."
        )
      );
      slot.append(box);
    }
    if (id === "live" && bot.source === "status_md_fallback") {
      const box = el("div", "callout callout-info");
      box.append(
        el(
          "div",
          "fleet-callout-words",
          "This bot's server couldn't be read just now, so these figures come from the bot's last written status report. Line-by-line detail and history aren't available until it can be read again."
        )
      );
      slot.append(box);
    }
    slot.hidden = !slot.childElementCount;
  };

  const renderKpis = (id, bot) => {
    const host = $("fleet-kpis");
    host.textContent = "";
    const realized = bot.realized_pnl;
    const unrealized = bot.unrealized_pnl;
    const together = realized == null || unrealized == null ? null : Number(realized) + Number(unrealized);
    const counted = (n, words) => (n == null ? "How many isn't known" : words);
    const pace = bot.rewards_pace_est_day;
    const runDays = days(bot.uptime_hours);

    const value = makeKpi("Value now", fmtUsd(bot.equity), "", {
      explain: "Cash plus what the contracts it holds are worth at today's prices.",
    });
    startedLine(value.querySelector(".kpi-sub"), bot, metaFor(id, state.snapshot.fleet || {}));

    const tiles = [
      value,
      makeKpi("Cash", fmtUsd(bot.cash), "Not in any contract yet"),
      makeKpi("Contracts held, worth now", fmtUsd(bot.open_value), counted(bot.open_positions_count, `${fmtNum(bot.open_positions_count)} positions · paid ${fmtUsd(bot.open_cost)}`), {
        explain: "Contracts already bought, valued at today's prices. Each pays $1 if its side wins and $0 if not.",
      }),
      makeKpi(
        "Money in if filled",
        fmtUsd(bot.resting_at_risk),
        counted(bot.resting_quotes_count, `${fmtNum(bot.resting_quotes_count)} orders to buy · ${fmtNum(bot.closing_offers_count || 0)} offers to sell`),
        {
          explain: "What the orders waiting on the board would spend if every buy filled: each order's price × its contracts. Nothing is spent until an order fills. Offers to sell contracts we already hold use none.",
        }
      ),
      makeKpi("Locked-in profit/loss", fmtSignedUsd(realized), "From bets that are finished", {
        tone: toneCls(realized),
        explain: "Profit or loss that's settled for good: markets that ended, and contracts closed out by pairing a yes with a no.",
      }),
      makeKpi("Paper profit/loss on what we hold", fmtSignedUsd(unrealized), `Both together: ${fmtSignedUsd(together)}`, {
        tone: toneCls(unrealized),
        explain: "What the contracts we still hold would gain or lose if sold at today's prices. It keeps moving until those markets end.",
      }),
      makeKpi(
        "Rewards earned",
        fmtUsd(bot.estimated_rewards),
        id === "live" ? "The bot's own count" : runDays ? `Over ${runDays.toFixed(1)} days of running` : "The bot's own count",
        {
          badgeText: "Estimate",
          badgeKind: "estimate",
          explain: "Kalshi pays traders for keeping orders on the board. This is the bot's own count of what it has earned. Kalshi only pays a market's reward once it reaches $1.",
        }
      ),
    ];

    if (id === "live") {
      const paid = bot.verified_credits_usd ?? bot.credited_usd;
      const est = Number(bot.estimated_rewards || 0);
      const share = paid != null && est > 0 ? `${Math.round((100 * Number(paid)) / est)}% of the estimate` : "Cash Kalshi added";
      const waiting = bot.awaiting_credit_est_usd != null ? ` · ${fmtUsd(bot.awaiting_credit_est_usd)} still expected (estimate)` : "";
      tiles.push(
        makeKpi("Kalshi actually paid", fmtUsd(paid), `${share}${waiting}`, {
          badgeText: "Verified",
          badgeKind: "good",
          tone: "up",
          explain: "Reward cash Kalshi has really put in the account, checked against the exchange.",
        })
      );
    } else if (id === "demo") {
      tiles.push(
        makeKpi("Demo exchange credited", fmtSignedUsd(bot.credited_usd), "Cash change its trades don't explain", {
          badgeText: "Fake money",
          badgeKind: "sim",
          tone: toneCls(bot.credited_usd),
          explain: "Cash the demo exchange added or took away that the bot's own trades don't account for. On the real account, this is how paid rewards show up.",
        })
      );
    } else {
      tiles.push(
        makeKpi("Reward pace", pace != null ? `${fmtUsd(pace)} a day` : "--", "Practice bot: nothing is actually paid", {
          badgeText: "Estimate",
          badgeKind: "estimate",
          explain: "Rewards earned (estimate) divided by the days it has been running.",
        })
      );
    }
    host.append(...tiles);
  };

  const showChart = (chartId, emptyId, hasData, emptyText) => {
    const host = $(chartId);
    const empty = $(emptyId);
    host.hidden = !hasData;
    empty.hidden = hasData;
    if (!hasData) empty.textContent = emptyText;
  };

  const noHistoryText = (id, bot) => {
    if (id === "live" && bot.source === "status_md_fallback") {
      return "No history to chart: its server couldn't be read, so only its latest figures are known.";
    }
    return "No history recorded for this bot yet.";
  };

  const renderEquityChart = (id, bot, series) => {
    const hasData = series.length > 0;
    showChart("chart-fleet-eq", "fleet-eq-empty", hasData, noHistoryText(id, bot));
    if (!hasData) {
      renderLegend("leg-fleet-eq", []);
      return;
    }
    const chart = ensureChart(
      "chart-fleet-eq",
      (c) => ({
        eq: c.addAreaSeries(areaSeriesOptions(palette.sky)),
        cash: c.addLineSeries(lineSeriesOptions(palette.orchid, { dashed: true, lineWidth: 1, lastValueVisible: false, priceLineVisible: false })),
      }),
      280
    );
    if (!chart) return;
    chart.series.eq.setData(series.map((p) => ({ time: p.time, value: p.equity })));
    chart.series.cash.setData(series.map((p) => ({ time: p.time, value: p.cash })));
    if (chart.startLine) {
      chart.series.eq.removePriceLine(chart.startLine);
      chart.startLine = null;
    }
    if (bot.initial_bankroll != null) {
      chart.startLine = chart.series.eq.createPriceLine({
        price: Number(bot.initial_bankroll),
        color: withAlpha(palette.muted, 0.7),
        lineWidth: 1,
        lineStyle: LINE_DOTTED,
        axisLabelVisible: true,
        title: "Start",
      });
    }
    if (chart.botShown !== id) {
      chart.chart.timeScale().fitContent();
      chart.botShown = id;
    }
    const last = series[series.length - 1];
    renderLegend("leg-fleet-eq", [
      { label: "Value", value: fmtUsd(last.equity), color: palette.sky },
      { label: "Cash", value: fmtUsd(last.cash), color: palette.orchid, dashed: true },
      { label: "Started with", value: fmtUsd(bot.initial_bankroll), color: palette.muted },
    ]);
  };

  const renderRewardsChart = (id, bot, series) => {
    const hasData = series.length > 0;
    showChart("chart-fleet-rw", "fleet-rw-empty", hasData, noHistoryText(id, bot));
    if (!hasData) {
      renderLegend("leg-fleet-rw", []);
      return;
    }
    const chart = ensureChart(
      "chart-fleet-rw",
      (c) => ({
        est: c.addAreaSeries(areaSeriesOptions(palette.estimate)),
        cred: c.addLineSeries(lineSeriesOptions(palette.good)),
      }),
      280
    );
    if (!chart) return;
    chart.series.est.setData(series.map((p) => ({ time: p.time, value: p.estimated_rewards })));
    chart.series.cred.setData(series.filter((p) => p.credited != null).map((p) => ({ time: p.time, value: p.credited })));
    if (chart.verifiedLine) {
      chart.series.est.removePriceLine(chart.verifiedLine);
      chart.verifiedLine = null;
    }
    if (id === "live" && bot.verified_credits_usd != null) {
      chart.verifiedLine = chart.series.est.createPriceLine({
        price: Number(bot.verified_credits_usd),
        color: withAlpha(palette.good, 0.6),
        lineWidth: 1,
        lineStyle: LINE_DOTTED,
        axisLabelVisible: true,
        title: "Paid",
      });
    }
    if (chart.botShown !== id) {
      chart.chart.timeScale().fitContent();
      chart.botShown = id;
    }
    const last = series[series.length - 1];
    const legend = [{ label: "Rewards earned (estimate)", value: fmtUsd(last.estimated_rewards), color: palette.estimate }];
    if (id === "live") {
      legend.push({ label: "Kalshi actually paid", value: fmtUsd(bot.verified_credits_usd ?? 0), color: palette.good });
    } else if (id === "demo") {
      legend.push({ label: "Demo exchange credited (fake money)", value: fmtSignedUsd(bot.credited_usd ?? 0), color: palette.good });
    }
    renderLegend("leg-fleet-rw", legend);
  };

  const programRow = (color, label, detail, amount) => {
    const row = el("div", "fleet-prog-row");
    const sw = el("span", "leg-swatch");
    sw.style.background = color;
    const words = el("div", "fleet-prog-words");
    words.append(el("span", "fleet-prog-label", label), el("span", "fleet-prog-detail", detail));
    row.append(sw, words, el("span", "fleet-prog-amount", fmtUsd(amount)));
    return row;
  };

  const plural = (n, one, many) => `${fmtNum(n)} ${Number(n) === 1 ? one : many}`;

  const renderPrograms = (id, bot) => {
    const host = $("fleet-programs");
    const badgeHost = $("fleet-programs-badge");
    const sub = $("fleet-programs-sub");
    host.textContent = "";
    badgeHost.textContent = "";
    const pb = bot.program_breakdown;

    if (id === "live" || !pb) {
      const paid = bot.verified_credits_usd ?? bot.credited_usd;
      const est = Number(bot.estimated_rewards || 0);
      sub.textContent = "The bot's estimate next to what Kalshi has really paid into its real-money account.";
      if (paid != null) badgeHost.append(badge("Verified", "good"));
      const box = el("div", "fleet-paid-box");
      const line = el("div", "fleet-paid-line");
      line.append(
        el("span", "fleet-paid-big", fmtUsd(paid)),
        el("span", "fleet-paid-of", `paid of ${fmtUsd(est)} estimated`)
      );
      const meter = el("div", "meter");
      const fill = el("div", "meter-fill");
      const pct = paid != null && est > 0 ? (100 * Number(paid)) / est : 0;
      if (pct > 100) fill.classList.add("past");
      fill.style.width = `${Math.max(2, Math.min(100, pct))}%`;
      meter.append(fill);
      box.append(line, meter);
      const notes = el("div", "fleet-paid-notes");
      if (paid != null && est > 0) notes.append(el("span", null, `Kalshi paid ${Math.round(pct)}% of what the bot estimated.`));
      if (bot.awaiting_credit_est_usd != null) notes.append(el("span", null, `Still expected: ${fmtUsd(bot.awaiting_credit_est_usd)} (estimate).`));
      notes.append(el("span", null, "This bot's rewards aren't split by program here."));
      box.append(notes);
      host.append(box);
      return;
    }

    badgeHost.append(badge("Estimate", "estimate"));
    sub.textContent =
      id === "demo"
        ? "The demo exchange's reward programs, split by Kalshi's $1 rule. Fake money: these are estimates, not payments."
        : "Split by Kalshi's $1 rule. Practice bot: amounts are what Kalshi would pay if this were real money.";

    const endedUnpaid = Math.max(0, (pb.programs_ended || 0) - (pb.programs_ended_paying || 0));
    const runningUnder = Math.max(0, (pb.programs_running || 0) - (pb.programs_running_paying || 0));
    const parts = [
      {
        color: palette.good,
        label: "Reward programs ended and paid",
        detail: `${plural(pb.programs_ended_paying || 0, "program", "programs")} reached $1`,
        amount: pb.payable_ended,
      },
      {
        color: withAlpha(palette.muted, 0.55),
        label: "Ended below $1, not paid",
        detail: `${plural(endedUnpaid, "program", "programs")} fell short`,
        amount: pb.forfeited_ended,
      },
      {
        color: palette.estimate,
        label: "Still running, above $1",
        detail: `${plural(pb.programs_running_paying || 0, "program", "programs")}, on course to pay`,
        amount: pb.running_at_or_above_floor,
      },
      {
        color: withAlpha(palette.estimate, 0.4),
        label: "Still running, below $1",
        detail: `${plural(runningUnder, "program", "programs")}, paid only if they reach $1`,
        amount: pb.running_below_floor,
      },
      {
        color: withAlpha(palette.muted, 0.3),
        label: "Not matched to a program",
        detail: "Earned where the program's dates weren't recorded",
        amount: pb.untracked,
      },
    ];
    const total = parts.reduce((s, p) => s + Math.max(0, Number(p.amount || 0)), 0);
    const stack = el("div", "fleet-stack");
    for (const p of parts) {
      const v = Math.max(0, Number(p.amount || 0));
      if (!total || v <= 0) continue;
      const seg = el("span", "fleet-stack-seg");
      seg.style.background = p.color;
      seg.style.flexGrow = String(v);
      stack.append(seg);
    }
    if (!total) stack.classList.add("is-empty");
    host.append(stack);
    const list = el("div", "fleet-prog-list");
    for (const p of parts) list.append(programRow(p.color, p.label, p.detail, p.amount));
    host.append(list);
  };

  const meterList = (items, { color } = {}) => {
    const list = el("div", "fleet-bars");
    const maxV = Math.max(...items.map((x) => x.value), 1);
    for (const item of items) {
      const row = el("div", "fleet-bar-row");
      const top = el("div", "fleet-bar-top");
      top.append(el("span", "fleet-bar-label", item.label), el("span", "fleet-bar-value", item.display ?? fmtNum(item.value)));
      const track = el("div", "bar-track");
      const fill = el("div", color ? "bar-fill solid" : "bar-fill");
      if (color) fill.style.setProperty("--fill", color);
      fill.style.width = `${Math.max(2, (100 * item.value) / maxV)}%`;
      track.append(fill);
      row.append(top, track);
      list.append(row);
    }
    return list;
  };

  const renderControls = (id, bot) => {
    const host = $("fleet-controls-body");
    host.textContent = "";

    const cancelHead = el("div", "sub-head fleet-first-head");
    cancelHead.append(
      term(
        "Why orders were pulled, last 24 hours",
        "Each order is pulled by the first safety rule it breaks. 'Price moved' means the best price on the board changed, so the bot moved its order to keep its place in line."
      )
    );
    host.append(cancelHead);
    const reasons = bot.cancel_reasons_24h || [];
    if (!reasons.length) {
      host.append(emptyState(bot.status === "halted" ? "No orders pulled: the bot is halted." : "No orders pulled in the last 24 hours."));
    } else {
      host.append(meterList(reasons.map((c) => ({ label: cancelWords(c.reason), value: Number(c.count || 0) }))));
    }

    host.append(el("div", "sub-head", "Settings changed while running"));
    const ovs = bot.runtime_overrides;
    if (!ovs) {
      host.append(el("p", "fleet-quiet", "Not known for this bot."));
    } else if (!ovs.length) {
      host.append(el("p", "fleet-quiet", "None. It's running exactly as its settings file says."));
    } else {
      const list = el("div", "fleet-overrides");
      for (const o of ovs) {
        const row = el("div", "fleet-override");
        row.append(
          el("span", "fleet-override-name mono", o.setting),
          el("span", "fleet-override-values", `Settings file: ${JSON.stringify(o.config)} · Running with: ${JSON.stringify(o.now)}`)
        );
        list.append(row);
      }
      host.append(list);
    }

    const pausedHead = el("div", "sub-head");
    pausedHead.append(term("Market groups switched off", "Groups of markets, named by the start of their ticker, that the bot has been told to skip. Set in its settings file or switched off by hand."));
    host.append(pausedHead);
    const paused = bot.paused_families;
    if (!paused) {
      host.append(el("p", "fleet-quiet", "Not known for this bot."));
    } else if (!paused.length) {
      host.append(el("p", "fleet-quiet", "None. It may trade in any group."));
    } else {
      const chips = el("div", "fleet-chips");
      for (const fam of paused) chips.append(el("span", "fleet-chip mono", fam));
      host.append(chips);
    }

    if (bot.forecaster) {
      const fc = bot.forecaster;
      const head = el("div", "sub-head");
      head.append(
        term(
          "AI forecaster (paused)",
          "An AI model that predicted how markets would end. It's paused until its predictions prove better than the market's own prices."
        )
      );
      host.append(head);
      const box = el("div", "shield-box fleet-forecaster");
      const brier = el("p", "fleet-fc-line");
      brier.append(
        document.createTextNode(
          `Forecast error, lower is better: market price ${fc.brier_market ?? "--"}, AI blend ${fc.brier_blend ?? "--"}, AI model alone ${fc.brier_model ?? "--"}. `
        ),
        explain(
          "This is the Brier score: the average squared gap between a forecast and what happened. 0 is perfect; picking 50% every time scores 0.25.",
          "Forecast error"
        )
      );
      box.append(
        el(
          "p",
          "fleet-fc-line",
          `Checked on ${fmtNum(fc.resolved_events)} of the ${fmtNum(fc.target_events)} finished events it needs, from ${fmtNum(fc.runs)} runs that cost ${fmtUsd(fc.cost_usd)}.`
        ),
        brier,
        el(
          "p",
          "fleet-fc-line",
          `Price-only baseline on ${fmtNum(fc.baseline_resolved)} finished markets (${fmtNum(fc.baseline_events)} events): ${fc.baseline_diff ?? "--"} against the market price (below zero means better).`
        )
      );
      host.append(box);
    }
  };

  const renderPositions = (id, bot) => {
    const host = $("fleet-pos-table");
    host.textContent = "";
    const rows = bot.open_positions || [];
    const held = Number(bot.open_positions_count || 0);
    $("fleet-pos-sub").textContent =
      "Bets already bought and waiting for their market to end, biggest loser first. Each contract pays $1 if its side wins." +
      (rows.length && rows.length < held ? ` Showing the ${rows.length} biggest losers of ${fmtNum(held)}.` : "");
    let emptyMsg = bot.open_positions_count == null ? "What it holds can't be read right now." : "No contracts held.";
    if (!rows.length && (bot.open_positions_count || 0) > 0) {
      emptyMsg = `${plural(bot.open_positions_count, "position", "positions")} held: paid ${fmtUsd(bot.open_cost)}, worth ${fmtUsd(bot.open_value)} now. Line-by-line detail isn't available from this bot right now.`;
    }
    const table = buildTable(
      [
        { label: "Market" },
        { label: "Side" },
        { label: "Contracts", num: true },
        { label: "Paid", num: true },
        { label: "Worth now", num: true, explain: "At today's market price. Where there's no reliable price, it's counted at what we paid." },
        { label: "Profit/loss", num: true },
        { label: "Pays if it wins", num: true, explain: "Contracts × $1: what the position pays if its side wins." },
      ],
      rows.map((p) => [
        marketCell(p.title, p.ticker),
        sideBadge(p.side),
        fmtNum(p.contracts),
        fmtUsd(p.cost),
        p.priced === false ? { text: `${fmtUsd(p.value)} at cost`, cls: "fleet-dim" } : fmtUsd(p.value),
        { text: fmtSignedUsd(p.pnl), cls: toneCls(p.pnl) },
        fmtUsd(Number(p.contracts || 0)),
      ]),
      emptyMsg
    );
    stackOnPhone(table, 0);
    host.append(table);
  };

  const renderResting = (id, bot) => {
    const host = $("fleet-rest-table");
    host.textContent = "";
    const rows = bot.resting_quotes || [];
    const waiting = Number(bot.resting_quotes_count || 0) + Number(bot.closing_offers_count || 0);
    $("fleet-rest-sub").textContent =
      "Offers that haven't been taken yet. Buys use money only if they fill; offers to sell contracts we hold use none." +
      (rows.length && rows.length < waiting ? ` Showing the ${rows.length} largest of ${fmtNum(waiting)}.` : "");
    let emptyMsg = bot.resting_quotes_count == null ? "Its orders can't be read right now." : "No orders waiting.";
    if (bot.resting_quotes_count != null && bot.status === "halted") emptyMsg = "No orders waiting: the bot is halted.";
    if (bot.resting_quotes_count != null && id === "live" && bot.status === "halted") {
      emptyMsg = realNow(state.snapshot.fleet || {}) ? "No orders: this bot is retired." : "No real-money orders right now: live trading is halted.";
    }
    if (waiting && !rows.length) {
      emptyMsg = `${fmtNum(waiting)} ${waiting === 1 ? "order" : "orders"} waiting. Line-by-line detail isn't available from this bot right now.`;
    }
    const table = buildTable(
      [
        { label: "Market" },
        { label: "Order" },
        {
          label: "Price",
          num: true,
          explain: "For a buy, what we'd pay per contract. For an offer to sell, what we'd get per contract.",
        },
        { label: "Contracts", num: true },
        { label: "Money in if filled", num: true, explain: "Price × contracts: what a buy uses if it fills. An offer to sell uses none." },
        {
          label: "Pays if it wins",
          num: true,
          explain:
            "A buy pays contracts × $1 if it fills and its side wins. For an offer to sell, it's what the sale brings in: the offer is placed as a buy of the other side, and a yes and a no pair off into $1, so it brings in $1 minus that price for each contract.",
        },
        { label: "Reward per day (estimate)", num: true, explain: "Our expected share of the market's daily reward while this order waits. An estimate." },
      ],
      rows.map((q) => {
        const contracts = Number(q.contracts || 0);
        const price = Number(q.price || 0);
        if (q.closing) {
          const held = q.side === "yes" ? "no" : "yes";
          return [
            marketCell(q.title, q.ticker),
            badge(`Sell our ${held}`, "neutral"),
            fmtCents(1 - price),
            fmtNum(contracts),
            fmtUsd(0),
            `${fmtUsd((1 - price) * contracts)} if sold`,
            q.reward_day != null ? { text: fmtUsd(q.reward_day), cls: "fleet-est" } : "--",
          ];
        }
        return [
          marketCell(q.title, q.ticker),
          badge(`Buy ${q.side === "yes" ? "yes" : "no"}`, "neutral"),
          fmtCents(price),
          fmtNum(contracts),
          fmtUsd(q.at_risk),
          fmtUsd(contracts),
          q.reward_day != null ? { text: fmtUsd(q.reward_day), cls: "fleet-est" } : "--",
        ];
      }),
      emptyMsg
    );
    stackOnPhone(table, 0);
    host.append(table);
  };

  const renderFills = (id, bot) => {
    const host = $("fleet-fills-table");
    host.textContent = "";
    const rows = (bot.recent_fills || []).slice(0, 15);
    const sub = $("fleet-fills-sub");
    sub.textContent =
      bot.fills_total != null
        ? `Orders another trader took, newest first. ${plural(bot.fills_total, "fill", "fills")} since it started.`
        : "Orders another trader took, newest first.";
    let emptyMsg = "No fills yet.";
    if (id === "live" && bot.source === "status_md_fallback") emptyMsg = "Fills can't be read from this bot's server right now.";
    const table = buildTable(
      [
        { label: "When" },
        { label: "Market" },
        { label: "Side" },
        { label: "Price", num: true },
        { label: "Contracts", num: true },
        { label: "Cost", num: true, explain: "Price × contracts." },
      ],
      rows.map((f) => [
        fmtTs(f.ts),
        marketCell(f.title, f.ticker),
        sideBadge(f.side),
        fmtCents(f.price),
        fmtNum(Math.round(Number(f.contracts || 0) * 100) / 100),
        fmtUsd(Number(f.price || 0) * Number(f.contracts || 0)),
      ]),
      emptyMsg
    );
    stackOnPhone(table, 1);
    host.append(table);
  };

  const renderRisk = (id, bot) => {
    const host = $("fleet-risk-table");
    host.textContent = "";
    const rows = (bot.risk_events || []).slice(0, 12);
    let emptyMsg = "Nothing recorded.";
    if (id === "live" && bot.source === "status_md_fallback") emptyMsg = "The safety log can't be read from this bot's server right now.";
    const table = buildTable(
      [{ label: "When" }, { label: "What happened" }, { label: "Details" }],
      rows.map((r) => {
        const [words, kind] = RISK_WORDS[r.kind] || [humanize(r.kind), "neutral"];
        const plain = r.kind === "halt" ? plainHalt(r.detail) : r.kind === "resume" ? "Restarted by hand after someone looked at why it stopped." : null;
        return [fmtTs(r.ts), badge(words, kind), { text: plain || r.detail, cls: "wrap-cell fleet-detail" }];
      }),
      emptyMsg
    );
    stackOnPhone(table, -1);
    host.append(table);
  };

  const renderSbeDemo = (demo) => {
    const host = $("fleet-sbe-demo");
    host.textContent = "";
    if (!demo || !demo.available) {
      host.append(emptyState("The demo exchange engine's records aren't available right now."));
      return;
    }
    const byStatus = {};
    for (const [k, v] of Object.entries(demo.orders_by_status || {})) {
      const key = k === "canceled" ? "cancelled" : k;
      byStatus[key] = (byStatus[key] || 0) + Number(v || 0);
    }
    const totalOrders = Object.values(byStatus).reduce((s, v) => s + v, 0);
    const fills = demo.fills || {};
    const rec = demo.reconcile_latest || {};
    const recTot = demo.reconcile_totals || {};
    const lat = demo.latency_ms || {};
    const drift = Number(rec.drift || 0);

    const kpis = el("div", "kpi-grid fleet-demo-kpis");
    kpis.append(
      makeKpi("Running for", `${Number(demo.uptime_hours || 0).toFixed(1)} hours`, `About ${(Number(demo.uptime_hours || 0) / 24).toFixed(1)} days`),
      makeKpi("Orders placed", fmtNum(totalOrders), `${fmtNum(byStatus.resting || 0)} waiting now · ${fmtNum(demo.closing_resting || 0)} of them offers to sell`),
      makeKpi("Fills", fmtNum(fills.count || 0), `${fmtUsd(fills.notional_usd)} traded, fake money`, {
        explain: "Orders another trader took. The dollar figure is price × contracts across every fill.",
      }),
      makeKpi("Our records vs the exchange's", `${fmtNum(drift)} ${drift === 1 ? "mismatch" : "mismatches"}`, `Latest check: ${fmtNum(rec.local_resting)} waiting orders on our side, ${fmtNum(rec.exchange_resting)} on the exchange`, {
        tone: drift === 0 ? "up" : "",
        explain: "The engine regularly compares the orders it thinks are waiting with what the exchange shows. A mismatch is an order only one side knows about.",
      })
    );
    host.append(kpis);

    const grid = el("div", "split-2 fleet-demo-grid");

    const ordersPanel = el("article", "panel");
    const oHead = el("div", "panel-head");
    const oWords = el("div");
    oWords.append(el("h2", null, "What happened to its orders"), el("div", "panel-sub", "Every order it has sent to the demo exchange, by how it ended up, and which strategy sent it."));
    oHead.append(oWords);
    ordersPanel.append(oHead);
    const statusOrder = ["filled", "cancelled", "expired", "closed_on_exchange", "resting"];
    const statusKeys = [...statusOrder.filter((k) => byStatus[k] != null), ...Object.keys(byStatus).filter((k) => !statusOrder.includes(k))];
    const statusItems = statusKeys.map((k) => ({ label: DEMO_STATUS_WORDS[k] || humanize(k), value: byStatus[k] }));
    if (statusItems.length) ordersPanel.append(meterList(statusItems));
    else ordersPanel.append(emptyState("No orders yet."));
    const rawStatus = demo.orders_by_status || {};
    if (rawStatus.canceled != null && rawStatus.cancelled != null) {
      ordersPanel.append(
        el("p", "fleet-quiet fleet-note", `Cancelled adds together the two spellings in its records (${fmtNum(rawStatus.canceled)} and ${fmtNum(rawStatus.cancelled)}).`)
      );
    }
    const engines = Object.entries(demo.orders_by_engine || {}).sort((a, b) => b[1] - a[1]);
    if (engines.length) {
      ordersPanel.append(el("div", "sub-head", "Which strategy sent them"));
      ordersPanel.append(meterList(engines.map(([k, v]) => ({ label: DEMO_ENGINE_WORDS[k] || humanize(k), value: Number(v || 0) })), { color: palette.sky }));
    }

    const checksPanel = el("article", "panel");
    const cHead = el("div", "panel-head");
    const cWords = el("div");
    cWords.append(el("h2", null, "Speed and checks"), el("div", "panel-sub", "How fast the exchange confirms its orders, and whether its records keep matching."));
    cHead.append(cWords);
    checksPanel.append(cHead);
    const facts = el("dl", "fleet-facts");
    const fact = (label, value, help) => {
      const dt = el("dt");
      if (help) dt.append(term(label, help));
      else dt.textContent = label;
      facts.append(dt, el("dd", null, value));
    };
    const ms = (v) => (v == null ? "--" : `${fmtNum(Math.round(Number(v)))} ms`);
    fact("Placing an order", `${ms(lat.avg_place)} on average · slowest ${ms(lat.max_place)}`, "Time from sending an order to the exchange confirming it. 1,000 ms is one second.");
    fact("Cancelling an order", `${ms(lat.avg_cancel)} on average · slowest ${ms(lat.max_cancel)}`, "Faster cancelling means less chance of being caught when a price jumps.");
    const checks = Number(recTot.checks || 0);
    const clean = Number(recTot.zero_drift_checks || 0);
    fact("Record checks", checks ? `${fmtNum(checks)} so far · ${fmtNum(clean)} found no mismatch (${fmtPct((100 * clean) / checks)})` : "None yet");
    fact("Mismatches found in total", fmtNum(recTot.total_drift || 0));
    fact(
      "Latest check",
      `${plural(rec.orphans || 0, "order", "orders")} only the exchange knew about · ${fmtNum(rec.stale || 0)} only we knew about`
    );
    const sources = Object.entries(fills.by_source || {});
    if (sources.length) {
      fact("How fills were found", sources.map(([k, v]) => `${fmtNum(v)} ${DEMO_FILL_SOURCE_WORDS[k] || humanize(k)}`).join(" · "));
    }
    fact("Fee check", FEE_CHECK_WORDS[demo.fee_check] || FEE_CHECK_WORDS.not_checked, "The engine refuses any order that would be charged a maker fee.");
    fact("Quote requests answered", fmtNum(demo.rfq_quotes_submitted || 0));
    if (rec.balance_usd != null) fact("Demo balance", `${fmtUsd(rec.balance_usd)}, fake money`);
    checksPanel.append(facts);

    grid.append(ordersPanel, checksPanel);
    host.append(grid);
  };

  const wholePct = (v) => {
    if (v == null) return "--";
    const n = Number(v);
    return Number.isInteger(n) ? `${n}%` : fmtPct(n);
  };

  const ROOM_LOW_SHARE = 25;

  const renderRealKpis = (bot) => {
    const host = $("fleet-real-kpis");
    host.textContent = "";
    const value = makeKpi("Value now", fmtUsd(bot.equity), "", {
      explain: "Cash plus Kalshi's own value for the contracts it holds.",
    });
    startedLine(value.querySelector(".kpi-sub"), bot, BOTS.sbe_live);
    const waiting = Number(bot.resting_quotes_count || 0);
    const offers = Number(bot.closing_offers_count || 0);
    host.append(
      value,
      makeKpi("Cash", fmtUsd(bot.cash), "Not in any contract yet", {
        explain: "Money in the account that isn't in a contract. Waiting orders don't spend it until they fill.",
      }),
      makeKpi("Money in if filled", fmtUsd(bot.resting_at_risk), `${plural(waiting, "order", "orders")} waiting to buy${offers ? ` · ${plural(offers, "offer", "offers")} to sell` : ""}`, {
        explain: "What the orders waiting on the board would spend if every buy filled: each order's price × its contracts. Nothing is spent until an order fills.",
      }),
      makeKpi("Contracts held, worth now", fmtUsd(bot.open_value), "Kalshi's own value · not listed one by one", {
        explain: "Kalshi's own value for the contracts the account holds. The bot's records list fills but not when markets settle, so positions aren't listed one by one.",
      })
    );
  };

  const renderRealChart = (bot) => {
    const series = dedupeSeries(bot.equity_series || []);
    const hasData = series.length > 0;
    showChart("chart-fleet-real-eq", "fleet-real-eq-empty", hasData, "No checks recorded for this bot yet.");
    if (!hasData) {
      renderLegend("leg-fleet-real-eq", []);
      return;
    }
    const chart = ensureChart(
      "chart-fleet-real-eq",
      (c) => ({
        eq: c.addAreaSeries(areaSeriesOptions(palette.good)),
        cash: c.addLineSeries(lineSeriesOptions(palette.sky, { dashed: true, lineWidth: 1, lastValueVisible: false, priceLineVisible: false })),
      }),
      280
    );
    if (!chart) return;
    chart.series.eq.setData(series.map((p) => ({ time: p.time, value: p.equity })));
    chart.series.cash.setData(series.map((p) => ({ time: p.time, value: p.cash })));
    if (chart.startLine) {
      chart.series.eq.removePriceLine(chart.startLine);
      chart.startLine = null;
    }
    if (bot.initial_bankroll != null) {
      chart.startLine = chart.series.eq.createPriceLine({
        price: Number(bot.initial_bankroll),
        color: withAlpha(palette.muted, 0.7),
        lineWidth: 1,
        lineStyle: LINE_DOTTED,
        axisLabelVisible: true,
        title: "Start",
      });
    }
    if (!chart.fitted) {
      chart.chart.timeScale().fitContent();
      chart.fitted = true;
    }
    const last = series[series.length - 1];
    renderLegend("leg-fleet-real-eq", [
      { label: "Value", value: fmtUsd(last.equity), color: palette.good },
      { label: "Cash", value: fmtUsd(last.cash), color: palette.sky, dashed: true },
      { label: "Started with", value: fmtUsd(bot.initial_bankroll), color: palette.muted },
    ]);
  };

  const roomRow = (label, help, equity, floor, top, foot) => {
    const row = el("div", "fleet-room");
    const head = el("div", "fleet-bar-top");
    head.append(term(label, help), el("span", "fleet-bar-value", equity == null || floor == null ? "--" : `${fmtUsd(Math.max(0, equity - floor))} left`));
    const track = el("div", "meter");
    const fill = el("div", "meter-fill");
    const share = equity != null && floor != null && top != null && top > floor ? Math.max(0, Math.min(100, (100 * (equity - floor)) / (top - floor))) : 0;
    if (share < ROOM_LOW_SHARE) fill.classList.add("past");
    fill.style.width = `${Math.max(2, share)}%`;
    track.append(fill);
    row.append(head, track, el("p", "fleet-room-foot", foot));
    return row;
  };

  const renderRealLimits = (bot) => {
    const host = $("fleet-real-limits");
    host.textContent = "";
    const equity = bot.equity == null ? null : Number(bot.equity);
    const list = el("div", "fleet-rooms");
    list.append(
      roomRow(
        "Today's loss stop",
        `If the account loses ${wholePct(bot.daily_loss_limit_pct)} in one UTC day, the bot cancels its orders and stops itself until it's restarted by hand.`,
        equity,
        bot.daily_loss_floor == null ? null : Number(bot.daily_loss_floor),
        bot.day_start_equity == null ? null : Number(bot.day_start_equity),
        `Today started at ${fmtUsd(bot.day_start_equity)}; it stops below ${fmtUsd(bot.daily_loss_floor)} (${wholePct(bot.daily_loss_limit_pct)} down).`
      ),
      roomRow(
        "Big-drop stop",
        `If the account falls ${wholePct(bot.max_drawdown_pct)} below its highest value, the bot cancels its orders and stops itself until it's restarted by hand.`,
        equity,
        bot.drawdown_floor == null ? null : Number(bot.drawdown_floor),
        bot.peak_equity == null ? null : Number(bot.peak_equity),
        `Its highest value is ${fmtUsd(bot.peak_equity)}; it stops below ${fmtUsd(bot.drawdown_floor)} (${wholePct(bot.max_drawdown_pct)} down).`
      )
    );
    host.append(list, el("p", "fleet-quiet fleet-note", "It also stops if its records and Kalshi's disagree two checks in a row."));
  };

  const renderRealCheck = (bot) => {
    const host = $("fleet-real-check");
    host.textContent = "";
    const rec = bot.reconcile_latest;
    if (!rec) {
      host.append(emptyState("No checks against Kalshi recorded yet."));
      return;
    }
    const tot = bot.reconcile_totals || {};
    const facts = el("dl", "fleet-facts");
    const fact = (label, value, help) => {
      const dt = el("dt");
      if (help) dt.append(term(label, help));
      else dt.textContent = label;
      facts.append(dt, el("dd", null, value));
    };
    fact("Latest check", fmtTs(rec.ts));
    fact("Cash on Kalshi", fmtUsd(rec.balance_usd), "The cash balance Kalshi reported for the account at that check.");
    fact("Orders waiting", `${fmtNum(rec.exchange_resting)} on Kalshi · ${fmtNum(rec.local_resting)} in the bot's records`);
    fact(
      "Mismatches",
      Number(rec.drift || 0) === 0
        ? "None"
        : `${plural(rec.orphans || 0, "order", "orders")} only Kalshi knew about · ${fmtNum(rec.stale || 0)} only the bot knew about`,
      "An order only one side knows about. The bot cancels any order of its own that only Kalshi knows about."
    );
    const checks = Number(tot.checks || 0);
    const clean = Number(tot.clean_checks || 0);
    fact("Checks so far", checks ? `${fmtNum(checks)} · ${fmtNum(clean)} with no mismatch` : "None yet");
    host.append(facts);
  };

  const realCancelWords = (c) => {
    if (c.reason) return REAL_CANCEL_WORDS[c.reason] || humanize(c.reason);
    if (c.status === "canceled") return "Cancelled by Kalshi, no reason recorded";
    if (c.status === "expired") return "Lapsed on Kalshi";
    return REAL_STATUS_WORDS[c.status] || humanize(c.status);
  };

  const renderRealOrders = (bot) => {
    const host = $("fleet-real-orders");
    host.textContent = "";
    const byStatus = {};
    for (const [k, v] of Object.entries(bot.orders_by_status || {})) {
      const key = k === "canceled" ? "cancelled" : k === "executed" ? "filled" : k;
      byStatus[key] = (byStatus[key] || 0) + Number(v || 0);
    }
    const order = ["resting", "filled", "cancelled", "expired", "closed_on_exchange"];
    const keys = [...order.filter((k) => byStatus[k] != null), ...Object.keys(byStatus).filter((k) => !order.includes(k))];
    if (!keys.length) {
      host.append(emptyState("No orders placed yet."));
      return;
    }
    host.append(meterList(keys.map((k) => ({ label: REAL_STATUS_WORDS[k] || humanize(k), value: byStatus[k] }))));
    const engines = Object.entries(bot.orders_by_engine || {}).sort((a, b) => b[1] - a[1]);
    if (engines.length) {
      host.append(el("div", "sub-head", "Which strategy placed them"));
      host.append(meterList(engines.map(([k, v]) => ({ label: ENGINE_WORDS[k] || humanize(k), value: Number(v || 0) })), { color: palette.sky }));
    }
    const reasons = bot.cancel_reasons || [];
    const head = el("div", "sub-head");
    head.append(
      term(
        "Why orders came down",
        "The bot takes an order down the moment a safety rule says the market is about to move against it, or when the reward it earns changes, and usually puts a new one up at a better price."
      )
    );
    host.append(head);
    if (!reasons.length) host.append(el("p", "fleet-quiet", "None taken down yet."));
    else host.append(meterList(reasons.map((c) => ({ label: realCancelWords(c), value: Number(c.count || 0) }))));
  };

  const renderRealResting = (bot) => {
    const host = $("fleet-real-rest-table");
    host.textContent = "";
    const rows = bot.resting_quotes || [];
    const waiting = Number(bot.resting_quotes_count || 0) + Number(bot.closing_offers_count || 0);
    const past = Number(bot.resting_rows_past_expiry || 0);
    $("fleet-real-rest-sub").textContent =
      "Real-money bids that haven't been taken yet. Nothing is spent until someone sells to us. Each order lapses on its own unless the bot renews it." +
      (rows.length && rows.length < waiting ? ` Showing ${rows.length} of ${fmtNum(waiting)}.` : "") +
      (past ? ` ${plural(past, "record", "records")} past the time Kalshi lapses them ${past === 1 ? "is" : "are"} left out.` : "");
    const emptyMsg = bot.status === "halted" ? "No orders waiting: the bot is halted." : "No real-money orders waiting right now.";
    const table = buildTable(
      [
        { label: "Market" },
        { label: "Strategy" },
        { label: "Order" },
        { label: "Price", num: true, explain: "For a buy, what we'd pay per contract. For an offer to sell, what we'd get per contract." },
        { label: "Contracts", num: true },
        { label: "Money in if filled", num: true, explain: "Price × contracts: what a buy uses if it fills. An offer to sell uses none." },
        {
          label: "Pays if it wins",
          num: true,
          explain:
            "A buy pays contracts × $1 if it fills and its side wins. For an offer to sell, it's what the sale brings in: the offer is placed as a buy of the other side, and a yes and a no pair off into $1, so it brings in $1 minus that price for each contract.",
        },
        { label: "Placed", num: true },
        { label: "Lapses", num: true, explain: "When the order lapses on Kalshi unless the bot renews it first." },
      ],
      rows.map((q) => {
        const contracts = Number(q.contracts || 0);
        const price = Number(q.price || 0);
        const lapses = q.expires_ts ? fmtTs(q.expires_ts) : "--";
        if (q.closing) {
          const held = q.side === "yes" ? "no" : "yes";
          return [
            marketCell(q.title, q.ticker),
            ENGINE_WORDS[q.engine] || humanize(q.engine),
            badge(`Sell our ${held}`, "neutral"),
            fmtCents(1 - price),
            fmtNum(contracts),
            fmtUsd(0),
            `${fmtUsd((1 - price) * contracts)} if sold`,
            fmtTs(q.placed_ts),
            lapses,
          ];
        }
        return [
          marketCell(q.title, q.ticker),
          ENGINE_WORDS[q.engine] || humanize(q.engine),
          badge(`Buy ${q.side === "yes" ? "yes" : "no"}`, "neutral"),
          fmtCents(price),
          fmtNum(contracts),
          fmtUsd(q.at_risk),
          fmtUsd(contracts),
          fmtTs(q.placed_ts),
          lapses,
        ];
      }),
      emptyMsg
    );
    stackOnPhone(table, 0);
    host.append(table);
  };

  const renderRealFills = (bot) => {
    const host = $("fleet-real-fills-table");
    host.textContent = "";
    const rows = (bot.recent_fills || []).slice(0, 15);
    const total = Number(bot.fills_total || 0);
    $("fleet-real-fills-sub").textContent = total
      ? `Orders another trader took, newest first. ${plural(total, "fill", "fills")} since it started, ${fmtUsd(bot.fill_notional)} in all. Kalshi values the contracts held at ${fmtUsd(bot.open_value)}.`
      : `Orders another trader took, newest first. Kalshi values the contracts held at ${fmtUsd(bot.open_value)}.`;
    const table = buildTable(
      [
        { label: "When" },
        { label: "Market" },
        { label: "Side" },
        { label: "Price", num: true },
        { label: "Contracts", num: true },
        { label: "Cost", num: true, explain: "Price × contracts, plus any fee Kalshi charged." },
      ],
      rows.map((f) => [
        fmtTs(f.ts),
        marketCell(f.title, f.ticker),
        sideBadge(f.side),
        fmtCents(f.price),
        fmtNum(Math.round(Number(f.contracts || 0) * 100) / 100),
        fmtUsd(Number(f.price || 0) * Number(f.contracts || 0) + Number(f.fee || 0)),
      ]),
      "None of its orders has filled yet."
    );
    stackOnPhone(table, 1);
    host.append(table);
  };

  const feeCheckFailed = (r) => r.kind === "fee_guard" && /"ok":false/.test(r.detail || "");

  const realEventDetail = (r) => {
    if (r.kind === "fee_guard") {
      const m = /"ok":(true|false),"series_checked":(\d+)/.exec(r.detail || "");
      if (m) return m[1] === "true" ? `Passed: none of the ${m[2]} market series it trades charges a fee on waiting orders.` : `Failed across ${m[2]} market series: quoting is blocked.`;
    }
    if (r.kind === "risk_halt") {
      const m = /"reason":"([^"]+)"/.exec(r.detail || "");
      const plain = m ? plainHalt(m[1]) : null;
      if (plain) return plain;
    }
    return r.detail;
  };

  const renderRealRisk = (bot) => {
    const host = $("fleet-real-risk-table");
    host.textContent = "";
    const rows = (bot.risk_events || []).slice(0, 12);
    const table = buildTable(
      [{ label: "When" }, { label: "What happened" }, { label: "Details" }],
      rows.map((r) => {
        const [words, kind] = feeCheckFailed(r) ? ["Fee check failed", "bad"] : REAL_EVENT_WORDS[r.kind] || [humanize(r.kind), "neutral"];
        return [fmtTs(r.ts), badge(words, kind), { text: realEventDetail(r), cls: "wrap-cell fleet-detail" }];
      }),
      "Nothing recorded."
    );
    stackOnPhone(table, -1);
    host.append(table);
  };

  const renderReal = (bot) => {
    if (bot.available === false) {
      $("fleet-real-kpis").replaceChildren(emptyState("The real-money bot's records can't be read right now."));
      return;
    }
    renderRealKpis(bot);
    renderRealChart(bot);
    renderRealLimits(bot);
    renderRealCheck(bot);
    renderRealOrders(bot);
    renderRealResting(bot);
    renderRealFills(bot);
    renderRealRisk(bot);
  };

  const renderFleet = () => {
    const snap = state.snapshot;
    if (!snap || !snap.fleet) return;
    const fleet = snap.fleet;
    const order = botOrder(fleet);
    if (!order.includes(state.fleetBot)) state.fleetBot = order[0];
    const id = state.fleetBot;
    const bot = fleet[id] || { available: false };
    const meta = metaFor(id, fleet);

    renderPicker(fleet);
    renderSelectedHead(id, bot, meta);
    const real = id === REAL_BOT;
    $("fleet-real-body").hidden = !real;
    const unread = !real && bot.available === false;
    $("fleet-ledger-body").hidden = real || unread;
    if (real) {
      renderReal(bot);
      renderSbeDemo(snap.sbe_demo);
      return;
    }
    if (unread) {
      $("fleet-callout").append(emptyState("This bot's records aren't available right now."));
      renderSbeDemo(snap.sbe_demo);
      return;
    }
    renderKpis(id, bot);

    const series = dedupeSeries(bot.equity_series || []);
    renderEquityChart(id, bot, series);
    renderRewardsChart(id, bot, series);
    renderPrograms(id, bot);
    renderControls(id, bot);
    renderPositions(id, bot);
    renderResting(id, bot);
    renderFills(id, bot);
    renderRisk(id, bot);
    renderSbeDemo(snap.sbe_demo);
  };

  PM.registerView("fleet", { render: renderFleet });
})();
