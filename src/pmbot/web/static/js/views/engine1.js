(() => {
  "use strict";

  const PM = window.PM;
  const {
    state,
    $,
    el,
    palette,
    fmtUsd,
    fmtSignedUsd,
    fmtNum,
    fmtTs,
    toneCls,
    badge,
    explain,
    term,
    emptyState,
    dedupeSeries,
    filterByTimeframe,
    ensureChart,
    renderLegend,
    makeKpi,
    buildTable,
    syncSeg,
    wireTimeframeSeg,
  } = PM;

  const WORDS = Object.freeze({
    net: "Rewards from markets that have reached Kalshi's $1 payout minimum, minus what filled orders have lost. Markets still under $1 are left out, because Kalshi pays them nothing unless they reach $1.",
    earned:
      "Our estimated share of each market's daily reward, counted second by second while our orders sat where Kalshi pays. This is a practice run, so Kalshi pays none of it.",
    payout: "Kalshi only pays a market's reward if it reaches at least $1 by the end of its period.",
    lost: "When an order fills, we own those contracts. This is what they're worth now, or what they paid out if the market has settled, minus what we paid for them.",
    dodged:
      "The safety filter cancels an order when the market looks about to move against it. We keep watching each cancelled order. If trades would have filled it anyway, we count what it would have lost.",
    missed:
      "The safety filter cancels an order when the market looks about to move against it. We keep watching each cancelled order. Right now the ones that would have filled would be up, so pulling them cost us this much.",
    moneyIn: "Price times contracts: what this order would spend if it filled. An offer to sell spends nothing.",
    pays: "Each contract pays $1 if its side wins, so this is contracts times $1. It only pays once the order has filled. For an offer to sell, it's what the sale would bring in.",
    queue: "Contracts already waiting at our price when we placed the order. They fill before ours does.",
    pool: "The whole market's daily reward, shared by everyone whose orders qualify. Our share is a small part of it.",
    worthNow:
      "What one contract on our side is worth now. That's the midpoint of the current buy and sell prices, or the last trade, or $1 or 0¢ once the market has settled.",
    result: "Worth now minus the price we paid, times contracts. For a pulled order it's what it would have made or lost had it stayed.",
  });

  const SHIELD_GROUPS = Object.freeze([
    { key: "safety", title: "Pulled for safety", color: () => palette.teal },
    { key: "earning", title: "Moved to keep earning", color: () => palette.sky },
    { key: "rules", title: "Other rule checks", color: () => palette.indigo },
  ]);

  const SHIELD_REASONS = Object.freeze({
    queue_drained: {
      group: "safety",
      name: "Line ahead emptied",
      fill: "Dodged: line emptied",
      text: "More than 60% of the orders ahead of ours in line disappeared, so ours was close to filling. We pulled it.",
    },
    family_contagion: {
      group: "safety",
      name: "Related market jumped",
      fill: "Dodged: related market moved",
      text: "A closely related market moved 2¢ or more within 30 seconds, or got hit by a big trade. We pulled our orders in its sister markets for a minute.",
    },
    sweep_detected: {
      group: "safety",
      name: "Big trade hit our price",
      fill: "Dodged: big trade",
      text: "A trade went through our price, or took 40% or more of the orders waiting there. That often means someone knows something, so we pulled ours.",
    },
    would_cross: {
      group: "safety",
      name: "Would have traded at once",
      fill: "Dodged: would trade at once",
      text: "Our price would have matched an order on the other side and filled immediately, so we cancelled it.",
    },
    ref_moved: {
      group: "earning",
      name: "Followed the paying price",
      text: "Kalshi pays most for orders at a reference price near the front of the line. That price moved, so we moved our order with it.",
    },
    share_zero: {
      group: "earning",
      name: "Stopped earning, moved",
      text: "Our order had slipped out of the range Kalshi pays for, so it was earning nothing. We moved it back in.",
    },
    below_price_min: {
      group: "rules",
      name: "Price fell under 15¢",
      text: "The price we'd need fell under 15¢. Cheap contracts that fill have tended to lose money, so we don't wait below that.",
    },
    side_below_target: {
      group: "rules",
      name: "Too few orders on our side",
      text: "Kalshi only pays on a side of the market when enough contracts are waiting there. That side dropped below Kalshi's target size, so we cancelled.",
    },
  });

  const plainCode = (raw) => {
    const words = String(raw || "").replace(/[_:]+/g, " ").trim();
    return words ? `Other: ${words}` : "Other";
  };

  const reasonInfo = (reason) => {
    const known = SHIELD_REASONS[reason];
    if (known) return { fill: `Dodged: ${known.name.toLowerCase()}`, ...known };
    const words = String(reason || "").replace(/[_:]+/g, " ").trim() || "other";
    return { group: "rules", name: plainCode(reason), fill: `Dodged: ${words}`, text: null };
  };

  const fmtContractPrice = (p) => {
    if (p == null || Number.isNaN(Number(p))) return "--";
    const n = Number(p);
    if (n >= 1) return "$1";
    return `${Number((n * 100).toFixed(1))}¢`;
  };

  const sideBadge = (side) => badge(String(side || "").toLowerCase() === "yes" ? "Yes" : "No", "neutral");

  const daysText = (hours) => {
    const days = Number(hours || 0) / 24;
    if (days >= 1) return `${days.toFixed(1)} days`;
    return `${Math.round(Number(hours || 0))} hours`;
  };

  const renderHero = (e1) => {
    const host = $("e1-hero");
    host.textContent = "";
    const net = Number(e1.net_payable_only_est_usd || 0);
    host.classList.toggle("lit-good", net >= 0);
    host.classList.toggle("lit-bad", net < 0);

    const top = el("div", "e1-hero-top");
    const name = el("span", "kpi-name");
    name.append(el("span", "e1-hero-label", "Net after losses (estimate)"), explain(WORDS.net, "Net after losses"));
    top.append(name, badge("Practice", "sim"));

    const figure = el("div", `e1-hero-val ${toneCls(net)}`, fmtSignedUsd(e1.net_payable_only_est_usd));

    const sum = el("div", "e1-sum");
    const line = (label, value, tone) => {
      const row = el("div", "e1-sum-row");
      row.append(el("span", "e1-sum-label", label), el("span", `e1-sum-val ${tone || ""}`.trim(), value));
      return row;
    };
    sum.append(
      line("Rewards from markets that will pay", fmtUsd(e1.payable_subtotal_est_usd)),
      line("Lost on filled orders", fmtSignedUsd(e1.real_fills_mtm_usd), toneCls(e1.real_fills_mtm_usd))
    );

    const allIn = el("p", "e1-hero-foot");
    allIn.append(
      document.createTextNode("If every market paid, even those still under $1: "),
      el("span", `e1-hero-foot-val ${toneCls(e1.net_all_in_est_usd)}`, fmtSignedUsd(e1.net_all_in_est_usd))
    );

    host.append(top, figure, sum, allIn);
  };

  const renderKpis = (e1) => {
    const host = $("e1-kpis");
    host.textContent = "";
    const ghost = Number(e1.counterfactual_mtm_avoided_usd || 0);
    const dodgedLoss = ghost <= 0;
    const saves = e1.counterfactual_saves_count || 0;
    host.append(
      makeKpi("Rewards earned so far", fmtUsd(e1.total_accrued_est_usd), `About ${fmtUsd(e1.pace_est_usd_day)} a day over ${daysText(e1.uptime_hours)}`, {
        explain: WORDS.earned,
        badgeText: "Estimate",
        badgeKind: "estimate",
      }),
      makeKpi(
        "Markets that will pay",
        `${fmtNum(e1.payable_markets_count || 0)} of ${fmtNum(e1.total_markets_count || 0)}`,
        `${fmtUsd(e1.payable_subtotal_est_usd)} of the rewards are in these`,
        { explain: WORDS.payout }
      ),
      makeKpi(
        "Lost on filled orders",
        fmtSignedUsd(e1.real_fills_mtm_usd),
        `${fmtNum(e1.real_fills_count || 0)} orders filled, ${fmtUsd(e1.real_fills_notional_usd)} put in`,
        { explain: WORDS.lost, tone: toneCls(e1.real_fills_mtm_usd) }
      ),
      makeKpi(
        dodgedLoss ? "Losses the safety filter dodged" : "Gains the safety filter passed up",
        fmtUsd(Math.abs(ghost)),
        `${fmtNum(saves)} pulled ${saves === 1 ? "order" : "orders"} would have filled, ${fmtUsd(e1.counterfactual_notional_usd)} in all`,
        {
          explain: dodgedLoss ? WORDS.dodged : WORDS.missed,
          badgeText: "Estimate",
          badgeKind: "estimate",
          tone: Math.abs(ghost) < 0.005 ? "" : dodgedLoss ? "up" : "dn",
        }
      )
    );
  };

  const usdAxis = (p) => fmtUsd(p, Math.abs(p) >= 10 ? 0 : 2);

  const renderCurve = (e1) => {
    const curve = filterByTimeframe(dedupeSeries(e1.curve || []), state.tf["e1-main"]);
    const host = $("chart-e1-main");
    if (!curve.length) {
      if (!state.charts["chart-e1-main"]) {
        host.textContent = "";
        host.append(emptyState("No rewards recorded yet. The chart starts once the practice run places its first order."));
      }
      $("leg-e1-main").textContent = "";
      return;
    }
    if (!state.charts["chart-e1-main"] && host.querySelector(".empty-state")) host.textContent = "";
    const ch = ensureChart(
      "chart-e1-main",
      (chart) => {
        chart.applyOptions({ localization: { priceFormatter: usdAxis } });
        return {
          acc: chart.addAreaSeries(PM.areaSeriesOptions(palette.estimate)),
          mtm: chart.addLineSeries(PM.lineSeriesOptions(palette.bad, { dashed: true })),
          net: chart.addLineSeries(PM.lineSeriesOptions(palette.good)),
        };
      },
      330
    );
    if (!ch) return;
    ch.series.acc.setData(curve.map((p) => ({ time: p.time, value: p.accrued_est })));
    ch.series.mtm.setData(curve.map((p) => ({ time: p.time, value: p.fill_mtm })));
    ch.series.net.setData(curve.map((p) => ({ time: p.time, value: p.net_est })));
    if (!ch.fitted) {
      ch.chart.timeScale().fitContent();
      ch.fitted = true;
    }
    const last = curve[curve.length - 1];
    renderLegend("leg-e1-main", [
      { label: "Rewards earned (estimate)", value: fmtUsd(last.accrued_est), color: palette.estimate },
      { label: "Lost on filled orders", value: fmtSignedUsd(last.fill_mtm), color: palette.bad, tone: toneCls(last.fill_mtm), dashed: true },
      { label: "Net, all markets (estimate)", value: fmtSignedUsd(last.net_est), color: palette.good, tone: toneCls(last.net_est) },
    ]);
  };

  const renderFloorBoard = (e1) => {
    const all = e1.markets || [];
    const note = $("e1-floor-note");
    const total = e1.total_markets_count || 0;
    note.textContent =
      all.length && total > all.length
        ? `The ${fmtNum(all.length)} markets with the most rewards, out of ${fmtNum(total)} we've earned in.`
        : `${fmtNum(all.length)} ${all.length === 1 ? "market" : "markets"} we've earned in.`;

    const board = $("e1-floor-board");
    board.textContent = "";
    const shown = all.filter((m) => {
      if (state.e1Filter === "payable") return m.payable;
      if (state.e1Filter === "accruing") return !m.payable;
      return true;
    });
    if (!shown.length) {
      const words =
        state.e1Filter === "accruing"
          ? `None of these ${fmtNum(all.length)} markets are still under $1.`
          : state.e1Filter === "payable"
            ? "No market has reached $1 yet."
            : "No rewards recorded yet.";
      board.append(emptyState(words));
      return;
    }
    for (const m of shown) {
      const row = el("div", "e1-floor-row");
      const head = el("div", "e1-floor-top");
      const left = el("div", "e1-floor-name");
      left.append(el("span", "ticker", m.ticker));
      if (m.active) {
        const now = el("span", "e1-quoting");
        now.append(el("span", "dot dot-good"), document.createTextNode("Quoting now"));
        left.append(now);
      }
      const right = el("div", "e1-floor-amt");
      right.append(
        el("span", "e1-floor-usd", fmtUsd(m.accrued_usd)),
        el("span", "e1-floor-state", m.payable ? "Will pay" : `${Math.round(Number(m.pct_of_floor || 0))}% of $1`)
      );
      head.append(left, right);
      const meter = el("div", "meter");
      const fill = el("div", `meter-fill${m.payable ? " past" : ""}`);
      fill.style.width = `${Math.max(2, Math.min(100, Number(m.pct_of_floor || 0)))}%`;
      meter.append(fill);
      row.append(head, meter);
      board.append(row);
    }
  };

  const renderTermBars = (host, items, maxValue) => {
    const list = el("div", "hbar-list e1-reasons");
    for (const item of items) {
      const row = el("div", "hbar-item");
      const label = el("span", "hbar-label e1-reason-label");
      if (item.explain) label.append(term(item.label, item.explain));
      else label.textContent = item.label;
      const track = el("div", "bar-track");
      const fill = el("div", "bar-fill solid");
      fill.style.setProperty("--fill", item.color);
      fill.style.width = `${Math.max(2, (100 * item.value) / Math.max(maxValue, 1))}%`;
      track.append(fill);
      row.append(label, track, el("span", "hbar-value", fmtNum(item.value)));
      list.append(row);
    }
    host.append(list);
  };

  const renderShield = (e1) => {
    const summary = $("e1-shield-summary");
    summary.textContent = "";
    const saves = e1.counterfactual_saves_count || 0;
    const fills = e1.real_fills_count || 0;
    const ghost = Number(e1.counterfactual_mtm_avoided_usd || 0);
    const verdict = el("div", `callout ${ghost <= 0 ? "callout-good" : "callout-warn"}`);
    const pulled =
      ghost <= 0
        ? `It pulled ${fmtNum(saves)} ${saves === 1 ? "order" : "orders"} that would have filled anyway. Together they'd be down ${fmtUsd(Math.abs(ghost))} now.`
        : `It pulled ${fmtNum(saves)} ${saves === 1 ? "order" : "orders"} that would have filled anyway. Together they'd be up ${fmtUsd(ghost)} now, so those pulls cost us.`;
    verdict.append(
      el(
        "span",
        null,
        `${pulled} ${fmtNum(fills)} ${fills === 1 ? "order" : "orders"} still filled, and ${fills === 1 ? "it is" : "those are"} ${Number(e1.real_fills_mtm_usd || 0) < 0 ? "down" : "up"} ${fmtUsd(Math.abs(Number(e1.real_fills_mtm_usd || 0)))}.`
      )
    );
    summary.append(verdict);

    const bars = $("e1-shield-bars");
    bars.textContent = "";
    const cancels = e1.shield_cancels || [];
    if (!cancels.length) {
      bars.append(emptyState("The safety filter hasn't pulled or moved any orders yet."));
      return;
    }
    const maxValue = Math.max(...cancels.map((c) => Number(c.count || 0)), 1);
    for (const group of SHIELD_GROUPS) {
      const items = cancels
        .map((c) => ({ c, info: reasonInfo(c.reason) }))
        .filter(({ info }) => info.group === group.key)
        .map(({ c, info }) => ({ label: info.name, explain: info.text, value: Number(c.count || 0), color: group.color() }));
      if (!items.length) continue;
      const total = items.reduce((s, x) => s + x.value, 0);
      const head = el("div", "sub-head e1-group-head");
      head.append(el("span", null, group.title), el("span", "e1-group-total", fmtNum(total)));
      bars.append(head);
      renderTermBars(bars, items, maxValue);
    }
  };

  const CARD_PREVIEW_COUNT = 5;
  const expandedCardLists = new Set();

  const renderCards = (host, cards, { emptyText, noun, gridClass = "" }) => {
    host.textContent = "";
    if (!cards.length) {
      host.append(emptyState(emptyText));
      return;
    }
    const expanded = expandedCardLists.has(host.id);
    const shown = expanded ? cards : cards.slice(0, CARD_PREVIEW_COUNT);
    const list = el("div", "e1-cards");
    for (const c of shown) {
      const card = el("div", "e1-card");
      const top = el("div", "e1-card-top");
      const title = el("div", "e1-card-title");
      title.append(...c.title);
      top.append(title);
      if (c.aside) top.append(c.aside);
      card.append(top);
      if (c.meta) {
        const meta = el("div", "e1-card-meta");
        meta.append(...c.meta);
        card.append(meta);
      }
      const grid = el("dl", `e1-card-grid ${gridClass}`.trim());
      for (const cell of c.cells) {
        const box = el("div", "e1-card-cell");
        const value = el("dd", cell.cls || null);
        value.textContent = cell.text;
        box.append(el("dt", null, cell.label), value);
        grid.append(box);
      }
      card.append(grid);
      list.append(card);
    }
    host.append(list);
    if (cards.length > CARD_PREVIEW_COUNT) {
      const more = el("button", "btn-quiet btn-more", expanded ? "Show fewer" : `Show all ${fmtNum(cards.length)} ${noun}`);
      more.type = "button";
      more.addEventListener("click", () => {
        if (expanded) expandedCardLists.delete(host.id);
        else expandedCardLists.add(host.id);
        renderEngine1();
      });
      host.append(more);
    }
  };

  const heldSide = (q) => (String(q.side || "").toLowerCase() === "yes" ? "No" : "Yes");

  const salePrice = (q) => 1 - Number(q.price || 0);

  const closingTag = (q) => {
    const tag = badge(`Selling our ${heldSide(q)}`, "neutral");
    tag.dataset.explain = `An offer to sell the ${heldSide(q)} contracts we already own, at ${fmtContractPrice(salePrice(q))} each, to close out an earlier fill. It's not a new bet. Kalshi lists it as a buy of ${heldSide(q) === "No" ? "Yes" : "No"} at ${fmtContractPrice(q.price)}, since a Yes and a No pair off into $1.`;
    tag.tabIndex = 0;
    return tag;
  };

  const quotePrice = (q) => fmtContractPrice(q.closing ? salePrice(q) : q.price);

  const quotePays = (q) => (q.closing ? `${fmtUsd(salePrice(q) * Number(q.contracts || 0))} if sold` : fmtUsd(q.contracts));

  const renderQuotes = (e1) => {
    const quotes = e1.active_quotes || [];
    const totals = $("e1-quote-totals");
    totals.textContent = "";
    if (quotes.length) {
      const waiting = e1.active_buys_count + e1.active_offers_count;
      const stat = (label, value, explainText) => {
        const box = el("div", "e1-total");
        const name = el("span", "e1-total-label");
        if (explainText) name.append(term(label, explainText));
        else name.textContent = label;
        box.append(name, el("span", "e1-total-val", value));
        return box;
      };
      totals.append(
        stat("Orders waiting", fmtNum(waiting)),
        stat("Money in if filled", fmtUsd(e1.active_buys_at_risk), "The sum of price times contracts for every buy order waiting. Nothing is spent until an order fills. Offers to sell spend nothing, so they're left out."),
        stat("Pays if all fill and win", fmtUsd(e1.active_buys_contracts), "Each contract pays $1 if its side wins. This adds up the contracts on every buy order waiting.")
      );
      if (quotes.length < waiting) totals.append(el("span", "e1-total-label", `The newest ${fmtNum(quotes.length)} are listed below.`));
    }

    const emptyText = "The practice run has no orders waiting right now.";
    const host = $("e1-quotes-table");
    host.textContent = "";
    host.append(
      buildTable(
        [
          { label: "Market" },
          { label: "Side" },
          { label: "Price", num: true },
          { label: "Contracts", num: true },
          { label: "Money in if filled", num: true, explain: WORDS.moneyIn },
          { label: "Pays if it wins", num: true, explain: WORDS.pays },
          { label: "Ahead of us in line", num: true, explain: WORDS.queue },
          { label: "Market's reward pool per day", num: true, explain: WORDS.pool },
          { label: "Placed" },
        ],
        quotes.map((q) => [
          { text: q.ticker, cls: "mono" },
          q.closing ? closingTag(q) : sideBadge(q.side),
          quotePrice(q),
          fmtNum(q.contracts),
          fmtUsd(q.at_risk),
          quotePays(q),
          fmtNum(q.initial_queue),
          fmtUsd(q.reward_day, 0),
          { text: fmtTs(q.placed_ts), cls: "e1-when" },
        ]),
        emptyText
      )
    );

    renderCards(
      $("e1-quotes-cards"),
      quotes.map((q) => ({
        title: [el("span", "ticker", q.ticker)],
        aside: q.closing ? closingTag(q) : sideBadge(q.side),
        meta: [document.createTextNode(`${quotePrice(q)} each, ${fmtNum(q.contracts)} contracts. Placed ${fmtTs(q.placed_ts)}`)],
        cells: [
          { label: "Money in if filled", text: fmtUsd(q.at_risk) },
          { label: "Pays if it wins", text: quotePays(q) },
          { label: "Ahead of us in line", text: fmtNum(q.initial_queue) },
          { label: "Market's reward pool per day", text: fmtUsd(q.reward_day, 0) },
        ],
      })),
      { emptyText, noun: "orders" }
    );
  };

  const resultCell = (f) => {
    const v = Number(f.mtm_usd || 0);
    if (!f.is_counterfactual) return { text: fmtSignedUsd(f.mtm_usd), cls: toneCls(f.mtm_usd) };
    if (Math.abs(v) < 0.005) return { text: "$0.00", cls: "e1-what-if" };
    if (v < 0) return { text: `Saved ${fmtUsd(Math.abs(v))}`, cls: "up" };
    return { text: `Missed ${fmtSignedUsd(v)}`, cls: "e1-what-if" };
  };

  const worthCell = (f) => {
    if (f.mark_side == null) return "--";
    const price = fmtContractPrice(f.mark_side);
    return String(f.mark_source || "").startsWith("settled") ? `${price}, settled` : price;
  };

  const fillTag = (f) => {
    const info = f.is_counterfactual ? reasonInfo(f.shield_reason) : null;
    const tag = badge(info ? info.fill : "Filled", "neutral");
    if (info && info.text) {
      tag.dataset.explain = `The safety filter pulled this order, then trades came that would have filled it. ${info.text}`;
      tag.tabIndex = 0;
    }
    return tag;
  };

  const renderFills = (e1) => {
    const fills = e1.fills || [];
    const emptyText = "No fills or close calls recorded yet.";
    const host = $("e1-fills-table");
    host.textContent = "";
    host.append(
      buildTable(
        [
          { label: "When" },
          { label: "What happened" },
          { label: "Market" },
          { label: "Side" },
          { label: "Paid", num: true },
          { label: "Contracts", num: true },
          { label: "Money in", num: true },
          { label: "Worth now", num: true, explain: WORDS.worthNow },
          { label: "Profit/loss", num: true, explain: WORDS.result },
        ],
        fills.map((f) => [
          { text: fmtTs(f.fill_ts), cls: "e1-when" },
          fillTag(f),
          { text: f.ticker, cls: "mono" },
          sideBadge(f.side),
          fmtContractPrice(f.price),
          fmtNum(f.contracts),
          fmtUsd(f.notional),
          worthCell(f),
          resultCell(f),
        ]),
        emptyText
      )
    );

    renderCards(
      $("e1-fills-cards"),
      fills.map((f) => {
        const result = resultCell(f);
        return {
          title: [el("span", "ticker", f.ticker)],
          aside: el("span", `e1-card-result ${result.cls}`.trim(), result.text),
          meta: [fillTag(f), document.createTextNode(` ${String(f.side || "").toLowerCase() === "yes" ? "Yes" : "No"}, ${fmtTs(f.fill_ts)}`)],
          cells: [
            { label: "Paid", text: fmtContractPrice(f.price) },
            { label: "Contracts", text: fmtNum(f.contracts) },
            { label: "Money in", text: fmtUsd(f.notional) },
            { label: "Worth now", text: worthCell(f) },
          ],
        };
      }),
      { emptyText, noun: "fills and close calls", gridClass: "four" }
    );
  };

  const renderEngine1 = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const e1 = snap.sbe.engine1_lip || {};
    renderHero(e1);
    renderKpis(e1);
    renderCurve(e1);
    renderFloorBoard(e1);
    renderShield(e1);
    renderQuotes(e1);
    renderFills(e1);
  };

  const wireEngine1 = () => {
    wireTimeframeSeg("e1-main", "chart-e1-main", () => PM.renderActiveTab());

    for (const btn of document.querySelectorAll("#e1-floor-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.e1Filter = btn.dataset.filter;
        syncSeg("e1-floor-filter", "filter", state.e1Filter);
        renderEngine1();
      });
    }
  };

  PM.registerView("engine1", { render: renderEngine1, wire: wireEngine1 });
})();
