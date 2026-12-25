(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, palette, withAlpha, fmtUsd, fmtPct, fmtNum, fmtClock, badge, term, emptyState, makeKpi, buildTable, renderLegend } = PM;

  const WORDS = Object.freeze({
    answerRate: "Of the distinct bundles we scored, the share where we found a price worth offering and a size that fits our limits.",
    scored:
      "We save each distinct bundle once, and at most one every 2 seconds, so a request repeated many times counts once. The bets, price gap and reasons panels use this sample.",
    seen: "Every request for quote Kalshi broadcast while the practice engine has been running since its last restart, repeats included.",
    legs: "A request bundles 2 to 6 bets. The bundle pays only if every bet in it wins, unless the request allows a miss.",
    unrelated:
      "We only price bundles of 2 to 6 bets from different events, series and games, so no bet can sway another. Related bets are much harder to price.",
    answered:
      "We priced each bet from its market, added a safety margin and Kalshi's fees, and found a price worth offering at a size within our limits.",
    odds: "Our estimate of the chance the bundle pays out, worked out from each bet's current market price.",
    size: "How much the requester wants to bet, in dollars, or in contracts when they didn't give a dollar amount.",
    yes: "The most we'd pay for one Yes contract on the whole bundle. A Yes contract pays $1 if the bundle wins.",
    no: "The most we'd pay for one No contract on the whole bundle. A No contract pays $1 if the bundle loses.",
    gap: "$1 minus our two prices added together. It's our cushion if both sides get taken.",
  });

  const INLINE_REASON_LIMIT = 4;

  const READINESS_WORDS = Object.freeze([
    {
      startsWith: "Ready for Demo Execution Gate",
      lead: "Next step.",
      text: "Answer requests on Kalshi's demo exchange, with fake money, to learn how often traders take our prices. Scoring requests alone can't show that.",
    },
  ]);

  const PRICE_CHECK = Object.freeze({
    name: "Price failed a check",
    text: "Our price broke one of Kalshi's quoting rules, for example both prices adding up to $1 or more.",
  });

  const RELATED_BETS = Object.freeze({
    name: "Related bets",
    text: "Two bets came from the same market, event, series or category, so one could sway the other.",
  });

  const UNCLEAR_PAYOUT = Object.freeze({
    name: "Unclear payout rule",
    text: "The request didn't say clearly how many bets may lose before the bundle stops paying.",
  });

  const REJECT_REASONS = Object.freeze({
    exceeds_risk_or_kelly_cap: {
      name: "Bigger than we'd bet",
      text: "The size asked for is more than we'd risk on one request. We cap each answer at $25 of the $500 practice bankroll, and less when our edge is thin.",
    },
    game_exposure_cap: {
      name: "Too much on one game",
      text: "Our open quotes and won bets on a game in this bundle would go over the $50 per-game cap (10% of the $500 practice bankroll).",
    },
    wide_leg_spread: {
      name: "A bet's price was unclear",
      text: "At least one bet in the bundle had its buy and sell prices more than 15¢ apart, so we couldn't tell what it's worth.",
    },
    insufficient_leg_depth: {
      name: "A bet's market was too thin",
      text: "At least one bet's market had fewer than 10 contracts waiting, too few to trust its price.",
    },
    leg_book_emptied: {
      name: "A bet's book suddenly emptied",
      text: "Waiting contracts on at least one bet dropped below a quarter of its recent 10-minute normal, such as during a live play or review.",
    },
    no_positive_ev_bid: {
      name: "No price that pays us",
      text: "After Kalshi's fees and our safety margin, no price left us expecting a profit.",
    },
    same_game_correlation: {
      name: "Two bets from one game",
      text: "Bets on the same game move together, and we only price bets that can't sway each other.",
    },
    same_window_correlation: {
      name: "Two bets ending in the same 15-minute window",
      text: "Short 15-minute bets that settle at the same time move together, and we only price bets that can't sway each other.",
    },
    same_hour_crypto_correlation: {
      name: "Two crypto bets ending in the same hour",
      text: "Crypto bets that settle in the same clock hour move together, and we only price bets that can't sway each other.",
    },
    missing_leg_orderbook: {
      name: "No prices for a bet",
      text: "We had no current prices for at least one bet in the bundle.",
    },
    too_few_legs: {
      name: "Only one bet",
      text: "A bundle needs at least two bets.",
    },
    duplicate_market_ticker: RELATED_BETS,
    duplicate_event_ticker: RELATED_BETS,
    duplicate_series_ticker: RELATED_BETS,
    duplicate_category: RELATED_BETS,
    missing_allowed_leg_misses: UNCLEAR_PAYOUT,
    invalid_allowed_leg_misses: UNCLEAR_PAYOUT,
    negative_bid: PRICE_CHECK,
    bid_at_or_above_one: PRICE_CHECK,
    both_bids_zero: PRICE_CHECK,
    invalid_tick_increment: PRICE_CHECK,
    sum_ge_one: PRICE_CHECK,
    dual_bid_exceeds_cap: PRICE_CHECK,
  });

  const plainCode = (raw) => {
    const words = String(raw || "").replace(/_+/g, " ").trim();
    return words ? `Other: ${words}` : "Other";
  };

  const parseReasons = (raw) => {
    const text = String(raw || "").trim();
    if (!text) return [];
    try {
      const parsed = JSON.parse(text);
      if (Array.isArray(parsed)) return parsed.map(String);
    } catch (_err) {
      return text
        .replace(/^\[|\]$/g, "")
        .replace(/"/g, "")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
    }
    return [text];
  };

  const describeReasons = (raw) => {
    const infos = [];
    for (const code of parseReasons(raw)) {
      const info = REJECT_REASONS[code] || { name: plainCode(code), text: null };
      if (!infos.includes(info)) infos.push(info);
    }
    return {
      name: infos.map((i) => i.name).join(" + ") || "No reason given",
      text: infos.map((i) => i.text).filter(Boolean).join(" ") || null,
    };
  };

  const fmtContractPrice = (p) => {
    if (p == null || Number.isNaN(Number(p))) return "--";
    return `${Number((Number(p) * 100).toFixed(1))}¢`;
  };

  const readinessFor = (stage) => {
    const text = String(stage || "");
    return READINESS_WORDS.find((r) => text.startsWith(r.startsWith)) || (text ? { lead: "Where it stands.", text } : null);
  };

  const renderKpis = (e2) => {
    const host = $("e2-kpis");
    host.textContent = "";
    host.append(
      makeKpi("Bundles we'd answer", fmtPct(e2.quoteable_pct), `${fmtNum(e2.dedup_quoted || 0)} of ${fmtNum(e2.dedup_evaluated || 0)} bundles we scored`, {
        explain: WORDS.answerRate,
        badgeText: "Practice",
        badgeKind: "sim",
        hero: true,
      }),
      makeKpi("Bundles scored", fmtNum(e2.dedup_evaluated || 0), "Each distinct bundle counted once", { explain: WORDS.scored }),
      makeKpi("Requests seen", fmtNum(e2.session_seen || 0), "Since the practice engine last restarted", { explain: WORDS.seen })
    );

    const avg = $("e2-avg-legs");
    avg.textContent = "";
    const label = el("span", "e2-avg-label");
    label.append(term("Average", WORDS.legs));
    avg.append(label, el("span", "e2-avg-val", `${e2.avg_legs || 0} bets`));
  };

  const renderFunnel = (e2) => {
    const host = $("e2-funnel");
    host.textContent = "";
    const seen = Number(e2.session_seen || 0);
    const share = (v) => (seen ? (100 * Number(v || 0)) / seen : 0);
    const stages = [
      { label: "Requests seen", value: seen, pct: seen ? 100 : 0 },
      { label: "Bets unrelated to each other", value: e2.session_independent || 0, pct: share(e2.session_independent), explain: WORDS.unrelated },
      { label: "We'd answer with a price", value: e2.session_quoted || 0, pct: share(e2.session_quoted), explain: WORDS.answered },
    ];
    for (const st of stages) {
      const row = el("div", "e2-stage");
      const head = el("div", "e2-stage-head");
      const name = el("span", "e2-stage-name");
      if (st.explain) name.append(term(st.label, st.explain));
      else name.textContent = st.label;
      const val = el("span", "e2-stage-val");
      val.append(el("span", "e2-stage-num", fmtNum(st.value)), el("span", "e2-stage-pct", fmtPct(st.pct)));
      head.append(name, val);
      const track = el("div", "bar-track");
      const fill = el("div", "bar-fill");
      fill.style.width = `${Math.max(st.value ? 1 : 0, Math.min(100, st.pct))}%`;
      track.append(fill);
      row.append(head, track);
      host.append(row);
    }

    const ready = $("e2-readiness");
    ready.textContent = "";
    const stage = readinessFor(e2.readiness_stage);
    ready.hidden = !stage;
    if (stage) {
      ready.className = "callout callout-info";
      const words = el("span");
      words.append(el("strong", "e2-ready-lead", stage.lead), document.createTextNode(` ${stage.text}`));
      ready.append(words);
    }
  };

  const renderSpread = (e2) => {
    const host = $("e2-spread-chart");
    const sub = $("e2-spread-sub");
    host.textContent = "";
    const buckets = new Map();
    for (const d of e2.spread_histogram || []) {
      const cents = Math.round(Number(d.spread_cents));
      if (!Number.isFinite(cents)) continue;
      buckets.set(cents, (buckets.get(cents) || 0) + Number(d.count || 0));
    }
    if (!buckets.size) {
      sub.textContent = "For each bundle we'd answer with both prices, the gap between them in cents.";
      host.append(emptyState("No bundles priced on both sides yet."));
      return;
    }
    const keys = Array.from(buckets.keys()).sort((a, b) => a - b);
    const total = keys.reduce((s, k) => s + buckets.get(k), 0);
    let peak = keys[0];
    for (const k of keys) if (buckets.get(k) > buckets.get(peak)) peak = k;
    let running = 0;
    let median = keys[0];
    for (const k of keys) {
      running += buckets.get(k);
      if (running >= total / 2) {
        median = k;
        break;
      }
    }
    sub.textContent = `For each of the ${fmtNum(total)} bundles we'd answer with both prices, the gap between them. The most common gap was ${peak}¢, and half were ${median}¢ or less.`;

    const lo = keys[0];
    const hi = keys[keys.length - 1];
    const maxCount = buckets.get(peak);
    const chart = el("div", "e2-hist");
    chart.setAttribute("role", "img");
    chart.setAttribute("aria-label", `Gap between our two prices, from ${lo}¢ to ${hi}¢. Most common ${peak}¢ with ${fmtNum(maxCount)} bundles.`);
    const plot = el("div", "e2-hist-plot");
    const axis = el("div", "e2-hist-axis");
    for (let c = lo; c <= hi; c++) {
      const count = buckets.get(c) || 0;
      const col = el("div", "e2-col");
      col.dataset.explain = `${c}¢ apart: ${fmtNum(count)} ${count === 1 ? "bundle" : "bundles"}`;
      col.style.setProperty("--h", count ? `${Math.max(1.5, (100 * count) / maxCount)}%` : "0%");
      col.append(el("div", "e2-col-bar"));
      if (c === peak) col.append(el("span", "e2-col-peak", fmtNum(count)));
      plot.append(col);
      const tick = el("span", "e2-tick");
      if (c % 5 === 0) tick.append(el("span", null, `${c}¢`));
      axis.append(tick);
    }
    chart.append(plot, axis);
    host.append(chart);
  };

  const renderLegs = (e2) => {
    const host = $("e2-legs-bars");
    host.textContent = "";
    const rows = e2.by_leg_count || [];
    const scoredColor = withAlpha(palette.sky, 0.4);
    if (!rows.length) {
      $("leg-e2-legs").textContent = "";
      host.append(emptyState("No bundles scored yet."));
      return;
    }
    renderLegend("leg-e2-legs", [
      { label: "Scored", value: "", color: scoredColor },
      { label: "We'd answer", value: "", color: palette.sky },
    ]);
    const maxEval = Math.max(...rows.map((r) => Number(r.evaluated || 0)), 1);
    const list = el("div", "e2-legs");
    for (const r of rows) {
      const evaluated = Number(r.evaluated || 0);
      const quoted = Number(r.quoted || 0);
      const track = el("div", "bar-track e2-leg-track");
      const all = el("div", "e2-leg-fill");
      all.style.width = `${Math.max(1, (100 * evaluated) / maxEval)}%`;
      all.style.background = scoredColor;
      const yes = el("div", "e2-leg-fill");
      yes.style.width = `${Math.max(quoted ? 1 : 0, (100 * quoted) / maxEval)}%`;
      yes.style.background = palette.sky;
      track.append(all, yes);
      const value = el("span", "e2-leg-val");
      value.append(
        el("span", "e2-leg-num", `${fmtNum(quoted)} of ${fmtNum(evaluated)}`),
        el("span", "e2-leg-pct", evaluated ? fmtPct((100 * quoted) / evaluated) : "--")
      );
      list.append(el("span", "e2-leg-label", `${r.legs} ${Number(r.legs) === 1 ? "bet" : "bets"}`), track, value);
    }
    host.append(list);
  };

  const renderRejects = (e2) => {
    const host = $("e2-reject-bars");
    host.textContent = "";
    const passed = Math.max(0, Number(e2.dedup_evaluated || 0) - Number(e2.dedup_quoted || 0));
    $("e2-reject-sub").textContent = passed
      ? `The ${fmtNum(passed)} scored ${passed === 1 ? "bundle" : "bundles"} we wouldn't answer, grouped by reason.`
      : "The scored bundles we wouldn't answer, grouped by reason.";
    const grouped = new Map();
    for (const r of e2.reject_reasons || []) {
      const info = describeReasons(r.reason);
      const prev = grouped.get(info.name) || { label: info.name, explain: info.text, value: 0 };
      prev.value += Number(r.count || 0);
      grouped.set(info.name, prev);
    }
    const items = Array.from(grouped.values()).sort((a, b) => b.value - a.value);
    if (!items.length) {
      host.append(emptyState("We'd answer every bundle scored so far."));
      return;
    }
    const maxValue = Math.max(...items.map((x) => x.value), 1);
    const spellOut = items.length <= INLINE_REASON_LIMIT;
    const list = el("div", `hbar-list e2-reasons${spellOut ? " spelled" : ""}`);
    for (const item of items) {
      const label = el("span", "hbar-label e2-reason-label");
      if (item.explain && !spellOut) label.append(term(item.label, item.explain));
      else label.textContent = item.label;
      const track = el("div", "bar-track");
      const fill = el("div", "bar-fill solid");
      fill.style.setProperty("--fill", palette.rosewood);
      fill.style.width = `${Math.max(2, (100 * item.value) / maxValue)}%`;
      track.append(fill);
      const row = el("div", "hbar-item");
      row.append(label, track, el("span", "hbar-value", fmtNum(item.value)));
      if (spellOut && item.explain) row.append(el("p", "e2-reason-text", item.explain));
      list.append(row);
    }
    host.append(list);
  };

  const sizeAsked = (r) => {
    if (r.target_cost != null) return fmtUsd(r.target_cost, Number(r.target_cost) % 1 ? 2 : 0);
    const n = Number(r.contracts || 0);
    return `${fmtNum(n)} ${n === 1 ? "contract" : "contracts"}`;
  };

  const CARD_PREVIEW_COUNT = 5;
  const expandedCardLists = new Set();

  const renderCards = (host, cards, { emptyText, noun }) => {
    host.textContent = "";
    if (!cards.length) {
      host.append(emptyState(emptyText));
      return;
    }
    const expanded = expandedCardLists.has(host.id);
    const shown = expanded ? cards : cards.slice(0, CARD_PREVIEW_COUNT);
    const list = el("div", "e2-cards");
    for (const c of shown) {
      const card = el("div", "e2-card");
      const top = el("div", "e2-card-top");
      const title = el("div", "e2-card-title");
      title.append(...c.title);
      top.append(title);
      if (c.aside) top.append(c.aside);
      card.append(top);
      const grid = el("dl", "e2-card-grid");
      for (const cell of c.cells) {
        const box = el("div", `e2-card-cell${cell.wide ? " wide" : ""}`);
        const value = el("dd", cell.cls || null);
        if (cell.node) value.append(cell.node);
        else value.textContent = cell.text;
        box.append(el("dt", null, cell.label), value);
        grid.append(box);
      }
      card.append(grid);
      if (c.meta) card.append(el("div", "e2-card-meta mono", c.meta));
      list.append(card);
    }
    host.append(list);
    if (cards.length > CARD_PREVIEW_COUNT) {
      const more = el("button", "btn-quiet btn-more", expanded ? "Show fewer" : `Show all ${fmtNum(cards.length)} ${noun}`);
      more.type = "button";
      more.addEventListener("click", () => {
        if (expanded) expandedCardLists.delete(host.id);
        else expandedCardLists.add(host.id);
        renderEngine2();
      });
      host.append(more);
    }
  };

  const whyNode = (r) => {
    const info = describeReasons(r.reject_reasons);
    const node = el("span", "e2-why", info.name);
    if (info.text) {
      node.dataset.explain = info.text;
      node.tabIndex = 0;
    }
    return node;
  };

  const decisionBadge = (r) => (r.should_quote ? badge("Would answer", "good") : badge("Pass", "neutral"));

  const priceOrDash = (p) => (p > 0 ? fmtContractPrice(p) : "--");

  const fmtOdds = (p) => {
    const pct = Number(p) * 100;
    if (!Number.isFinite(pct)) return "--";
    if (pct > 0 && pct < 0.05) return "Under 0.1%";
    if (pct < 100 && pct > 99.95) return "Over 99.9%";
    return fmtPct(pct);
  };

  const renderRecent = (e2) => {
    const recent = e2.recent || [];
    const emptyText = "No requests scored yet.";
    const host = $("e2-recent-table");
    host.textContent = "";
    host.append(
      buildTable(
        [
          { label: "When" },
          { label: "Decision" },
          { label: "Bets", num: true },
          { label: "Size asked", num: true, explain: WORDS.size },
          { label: "Our odds it wins", num: true, explain: WORDS.odds },
          { label: "We'd pay for Yes", num: true, explain: WORDS.yes },
          { label: "We'd pay for No", num: true, explain: WORDS.no },
          { label: "Gap", num: true, explain: WORDS.gap },
          { label: "Why we'd pass" },
          { label: "Series" },
        ],
        recent.map((r) => [
          { text: fmtClock(r.ts), cls: "e2-muted" },
          decisionBadge(r),
          fmtNum(r.leg_count),
          sizeAsked(r),
          fmtOdds(r.p_mid),
          priceOrDash(r.yes_bid),
          priceOrDash(r.no_bid),
          r.spread != null ? fmtContractPrice(r.spread) : "--",
          r.should_quote ? { text: "--", cls: "e2-muted" } : whyNode(r),
          { text: r.collection || "--", cls: "mono e2-muted" },
        ]),
        emptyText
      )
    );

    renderCards(
      $("e2-recent-cards"),
      recent.map((r) => {
        const cells = [
          { label: "Size asked", text: sizeAsked(r) },
          { label: "Our odds it wins", text: fmtOdds(r.p_mid) },
          { label: "Gap", text: r.spread != null ? fmtContractPrice(r.spread) : "--" },
          { label: "We'd pay for Yes", text: priceOrDash(r.yes_bid) },
          { label: "We'd pay for No", text: priceOrDash(r.no_bid) },
        ];
        if (!r.should_quote) cells.push({ label: "Why we'd pass", node: whyNode(r), wide: true });
        return {
          title: [decisionBadge(r), el("span", "e2-card-bets", `${fmtNum(r.leg_count)} ${Number(r.leg_count) === 1 ? "bet" : "bets"}`)],
          aside: el("span", "e2-card-when", fmtClock(r.ts)),
          cells,
          meta: r.collection || null,
        };
      }),
      { emptyText, noun: "requests" }
    );
  };

  const fmtMarginCents = (c) => {
    if (c == null || Number.isNaN(Number(c))) return "--";
    return `${Number(Number(c).toFixed(1))}¢`;
  };

  const fmtCentsFromFair = (c) => fmtMarginCents(c == null ? c : Math.abs(c));

  const renderOutcomes = (e2) => {
    const host = $("e2-outcomes");
    if (!host) return;
    host.textContent = "";
    const out = e2.outcomes || {};
    const cur = out.after_filter || {};
    const all = out.all || {};
    const useCur = Number(cur.checked || 0) > 0;
    const bucket = useCur ? cur : all;
    const checked = Number(bucket.checked || 0);
    const traded = Number(bucket.traded || 0);
    const wins = Number(bucket.would_win || 0);
    const ties = Number(bucket.ties || 0);

    if (!checked) {
      host.append(emptyState("Waiting for the first answered requests to close so we can check Kalshi's public trades."));
      return;
    }

    const lead = el("p", "e2-outcomes-lead");
    if (traded > 0) {
      const tieNote = ties ? ` (plus ${fmtNum(ties)} ${ties === 1 ? "tie" : "ties"})` : "";
      const winMargin = fmtCentsFromFair(bucket.median_winner_margin_cents);
      const ourMargin = fmtCentsFromFair(bucket.median_our_margin_cents);
      lead.textContent = `Of ${fmtNum(traded)} ${traded === 1 ? "request" : "requests"} Engine 2 would have quoted that someone traded, it would have won ${fmtNum(wins)}${tieNote}. The winning prices were typically ${winMargin} from fair; Engine 2 asks ${ourMargin}.`;
    } else {
      lead.textContent = `Checked ${fmtNum(checked)} recent ${checked === 1 ? "request" : "requests"} Engine 2 would have quoted; none of them traded yet.`;
    }
    host.append(lead);

    const stats = el("dl", "e2-outcomes-stats");
    const cells = [
      { label: "Checked", value: fmtNum(checked) },
      { label: "Traded by someone", value: fmtNum(traded) },
      { label: "We would have won", value: traded ? `${fmtNum(wins)} (${fmtPct(bucket.win_pct)})` : "0" },
      { label: "Winner's cushion", value: fmtMarginCents(bucket.median_winner_margin_cents) },
      { label: "Engine 2's cushion", value: fmtMarginCents(bucket.median_our_margin_cents) },
    ];
    for (const c of cells) {
      const box = el("div", "e2-outcomes-stat");
      box.append(el("dt", null, c.label), el("dd", null, c.value));
      stats.append(box);
    }
    host.append(stats);

    if (useCur && Number(all.traded || 0) > traded) {
      const note = el("p", "e2-outcomes-note");
      note.textContent = `Showing requests under the current rules. Including earlier checked bundles before the 15-minute rule: ${fmtNum(all.would_win || 0)} wins out of ${fmtNum(all.traded || 0)} traded.`;
      host.append(note);
    }
  };

  const renderEngine2 = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const e2 = snap.sbe.engine2_rfq || {};
    renderKpis(e2);
    renderOutcomes(e2);
    renderFunnel(e2);
    renderSpread(e2);
    renderLegs(e2);
    renderRejects(e2);
    renderRecent(e2);
  };

  PM.registerView("engine2", { render: renderEngine2 });
})();
