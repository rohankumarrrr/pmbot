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
    fmtPrice,
    fmtNum,
    fmtDuration,
    feedStoppedFor,
    fmtTs,
    toneCls,
    badge,
    explain,
    emptyState,
    dedupeSeries,
    ensureChart,
    renderLegend,
    makeKpi,
    buildTable,
    renderHBarList,
    syncSeg,
  } = PM;

  const COINS = Object.freeze({
    BRTI: { symbol: "BTC", name: "Bitcoin" },
    ETHUSD_RTI: { symbol: "ETH", name: "Ether" },
    SOLUSD_RTI: { symbol: "SOL", name: "Solana" },
  });

  const COIN_BY_SYMBOL = Object.freeze({ BTC: "Bitcoin", ETH: "Ether", SOL: "Solana" });

  const EXPLAIN = Object.freeze({
    cohorts:
      "Most realistic test: only bets since the practice simulator started making our orders wait in line behind orders already at the same price, like the real exchange does. Longer test: every bet since the safety filter was set to pull orders only when the price moves against us. More bets, but the early ones skipped the line, so their fills are less realistic.",
    range:
      "We reshuffled these results 2,000 times, picking rounds at random. In 95% of the reshuffles the return landed inside this range. If the range dips below zero, the profit so far could still be luck.",
    won: "Bets on markets that have already settled. A round is one coin at one closing time, with many price lines in it. Each market counts once, at its first fill, so repeat fills don't pad the record.",
    pulled:
      "When the coin's price moves against a waiting order, the safety filter cancels it. We keep watching those cancelled orders: this is what they would have made if we had left them and they had filled.",
    gap: "Return on the bets we kept minus the return the pulled bets would have made. Above zero means the filter is pulling the worse bets.",
    roi: "Profit divided by the total money put into the bets.",
    vrp: "Volatility risk premium: prices like these tend to assume bigger swings than actually happen, so taking the other side pays off on average. The bot only bets when this gap is at least 20 points.",
    swings:
      "Both are yearly volatility, the standard way to measure swings: a bigger number means bigger expected moves. Priced in is what Kalshi's prices assume. Seen is how much the coin has actually been moving lately.",
    line: "The price the market asks about, as in 'Will Bitcoin be above $52,999.99 at 5pm?'. Yes wins if the coin finishes above the line.",
    odds: "Our estimate of the chance that Yes wins, from how much the coin has been swinging.",
    kalshi: "Kalshi's best buy and sell prices for Yes, per $1 contract. 24¢ means the market gives Yes about a 24% chance.",
    mispricing: "How far Kalshi's price (the middle of its buy and sell prices) sat from our odds, in cents per $1 contract.",
    pull: "The safety filter cancels the order if the coin's price moves this many dollars against our bet before it fills.",
    price: "What one contract cost. It pays $1 if the bet wins, nothing if it loses.",
    kind: "Kept: an order the safety filter left alone. Pulled: an order the filter cancelled; we track what it would have done anyway.",
  });

  const SIGNAL_STATUS = Object.freeze({
    resting: { text: "Waiting", kind: "neutral" },
    filled: { text: "Filled", kind: "good" },
    delta_cancelled: { text: "Pulled by filter", kind: "neutral" },
    expired: { text: "Market closed", kind: "neutral" },
  });

  const pctRange = (low, high) => (low != null && high != null ? `${fmtPct(low, true)} to ${fmtPct(high, true)}` : "not enough data yet");

  const trimDecimal = (n) => (Number.isInteger(n) ? String(n) : n.toFixed(1));

  const fmtCentsPlain = (p) => (p == null ? "--" : `${trimDecimal(Math.round(Number(p) * 1000) / 10)}¢`);

  const fmtBidAsk = (bid, ask) =>
    bid == null || ask == null ? "--" : `${trimDecimal(Math.round(Number(bid) * 1000) / 10)}–${fmtCentsPlain(ask)}`;

  const marketCell = (ticker, sub) => {
    const wrap = el("div", "e3-market");
    wrap.append(el("span", "ticker", ticker), el("span", "e3-market-sub", sub));
    return wrap;
  };

  const fmtOdds = (p) => (p == null ? "--" : `${trimDecimal(Math.round(Number(p) * 1000) / 10)}%`);

  const fmtPts = (v) => (v == null || Number.isNaN(Number(v)) ? "--" : `${v > 0 ? "+" : ""}${Number(v).toFixed(1)} pts`);

  const fmtMispricing = (edge) => {
    if (edge == null) return "--";
    const cents = Math.abs(Number(edge)) * 100;
    if (cents < 0.05) return "None";
    return `${trimDecimal(Math.round(cents * 10) / 10)}¢ too ${Number(edge) < 0 ? "high" : "low"}`;
  };

  const fmtAxisUsd = (v) => {
    const n = Number(v);
    const digits = Math.abs(n) >= 1000 ? 0 : 2;
    return `$${n.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
  };

  const fmtAxisPnl = (v) => fmtSignedUsd(v, Math.abs(Number(v)) >= 100 ? 0 : 2);

  const fmtSince = (ts) =>
    ts
      ? new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })
      : "the start";

  const customFormat = (formatter, minMove = 0.01) => ({ type: "custom", formatter, minMove });

  const keepScroll = (host, build) => {
    const left = host.scrollLeft;
    const top = host.scrollTop;
    host.textContent = "";
    host.append(build());
    host.scrollLeft = left;
    host.scrollTop = top;
  };

  const toggleChart = (chartId, emptyId, hasData) => {
    const chart = $(chartId);
    const empty = $(emptyId);
    if (chart) chart.hidden = !hasData;
    if (empty) empty.hidden = hasData;
  };

  const subWithExplain = (card, text, explainText, label) => {
    let sub = card.querySelector(".kpi-sub");
    if (!sub) {
      sub = el("div", "kpi-sub");
      card.append(sub);
    }
    sub.textContent = "";
    sub.classList.add("e3-sub-term");
    sub.append(el("span", null, text), explain(explainText, label));
    return card;
  };

  const renderLead = (host, sh, gh) => {
    host.textContent = "";
    const figure = el("div", "e3-lead-figure");
    const top = el("div", "kpi-top");
    const name = el("span", "kpi-name");
    name.append(el("span", "kpi-label", "Practice profit"));
    top.append(name, badge("Practice", "sim"));
    figure.append(
      top,
      el("div", `e3-hero-val ${toneCls(sh.pnl_usd)}`, fmtSignedUsd(sh.pnl_usd)),
      el("div", "kpi-sub", `On ${fmtUsd(sh.staked_usd)} of practice bets. No real money.`)
    );

    const answers = el("ul", "e3-answers");
    const addAnswer = (dotKind, question, answer) => {
      const li = el("li", "e3-answer");
      const words = el("div");
      words.append(el("div", "e3-q", question), el("div", "e3-a", answer));
      li.append(el("span", `dot dot-${dotKind}`), words);
      answers.append(li);
    };

    const trades = Number(sh.trades || 0);
    if (!trades) {
      addAnswer("dim", "Is it winning?", "No practice bets have settled in this period yet.");
    } else if ((sh.pnl_usd || 0) >= 0) {
      addAnswer("good", "Is it winning?", `Yes, so far. Up ${fmtUsd(sh.pnl_usd)}, a ${fmtPct(sh.roi_pct, true)} return on the money bet.`);
    } else {
      addAnswer("bad", "Is it winning?", `No. Down ${fmtUsd(Math.abs(sh.pnl_usd))}, a ${fmtPct(sh.roi_pct, true)} return on the money bet.`);
    }

    if (sh.ci95_low_pct == null || sh.ci95_high_pct == null) {
      addAnswer("dim", "Is that proven?", "Not yet. There are too few settled bets to tell skill from luck.");
    } else if (sh.statistically_positive) {
      addAnswer("good", "Is that proven?", `Looks real. The likely range, ${pctRange(sh.ci95_low_pct, sh.ci95_high_pct)}, stays above zero.`);
    } else if (sh.ci95_high_pct < 0) {
      addAnswer("bad", "Is that proven?", `It's losing. The likely range, ${pctRange(sh.ci95_low_pct, sh.ci95_high_pct)}, sits below zero.`);
    } else {
      addAnswer("dim", "Is that proven?", `Not yet. The likely range, ${pctRange(sh.ci95_low_pct, sh.ci95_high_pct)}, still includes losing money.`);
    }

    if (!gh.trades || sh.roi_pct == null || gh.roi_pct == null) {
      addAnswer("dim", "Does the safety filter help?", "Too early to say: none of the bets it pulled have settled yet.");
    } else if (gh.roi_pct < sh.roi_pct) {
      addAnswer(
        "good",
        "Does the safety filter help?",
        `Yes. The bets it pulled would have returned ${fmtPct(gh.roi_pct, true)}, against ${fmtPct(sh.roi_pct, true)} on the bets we kept.`
      );
    } else {
      addAnswer(
        "bad",
        "Does the safety filter help?",
        `Not right now. The bets it pulled would have returned ${fmtPct(gh.roi_pct, true)}, against ${fmtPct(sh.roi_pct, true)} on the bets we kept.`
      );
    }

    host.append(figure, answers);
  };

  const renderKpis = (host, sh, gh) => {
    host.textContent = "";
    const gapPts = sh.roi_pct != null && gh.roi_pct != null ? sh.roi_pct - gh.roi_pct : null;
    host.append(
      subWithExplain(
        makeKpi("Return on money bet", fmtPct(sh.roi_pct, true), "", { explain: EXPLAIN.roi, tone: toneCls(sh.roi_pct) }),
        `Likely range ${pctRange(sh.ci95_low_pct, sh.ci95_high_pct)}`,
        EXPLAIN.range,
        "Likely range"
      ),
      makeKpi("Bets won", `${fmtNum(sh.wins || 0)} of ${fmtNum(sh.trades || 0)}`, `${fmtPct(sh.win_rate)} of settled bets, across ${fmtNum(sh.events || 0)} rounds`, {
        explain: EXPLAIN.won,
      }),
      makeKpi(
        "Pulled bets would have made",
        fmtSignedUsd(gh.pnl_usd),
        `${fmtPct(gh.roi_pct, true)} on ${fmtUsd(gh.staked_usd)} across ${fmtNum(gh.trades || 0)} bets`,
        { explain: EXPLAIN.pulled, tone: toneCls(gh.pnl_usd) }
      ),
      makeKpi("Kept bets vs pulled bets", fmtPts(gapPts), "Difference in return on money bet", {
        explain: EXPLAIN.gap,
        tone: toneCls(gapPts),
      })
    );
  };

  const renderRangePlot = (host, rows, verdictHost) => {
    host.textContent = "";
    const usable = rows.filter((r) => r.roi != null);
    if (!usable.length) {
      host.append(emptyState("No settled practice bets in this period yet."));
      verdictHost.textContent = "";
      return;
    }
    const values = [0];
    for (const r of usable) {
      values.push(r.roi);
      if (r.low != null) values.push(r.low);
      if (r.high != null) values.push(r.high);
    }
    const lo = Math.min(-5, Math.floor((Math.min(...values) - 1) / 5) * 5);
    const hi = Math.max(5, Math.ceil((Math.max(...values) + 1) / 5) * 5);
    const at = (v) => `${(100 * (v - lo)) / (hi - lo)}%`;

    const plot = el("div", "e3-range");
    for (const r of rows) {
      const row = el("div", "e3-range-row");
      const head = el("div", "e3-range-head");
      const name = el("div", "e3-range-name");
      const swatch = el("span", "leg-swatch");
      swatch.style.background = r.color;
      name.append(swatch, el("span", "e3-range-label", r.label), el("span", "e3-range-count", r.count));
      const val = el("div", "e3-range-val");
      val.append(el("span", `e3-range-roi ${toneCls(r.roi)}`, fmtPct(r.roi, true)), el("span", "e3-range-span", pctRange(r.low, r.high)));
      head.append(name, val);

      const track = el("div", "e3-range-track");
      track.dataset.explain = `${r.label}: return ${fmtPct(r.roi, true)}, likely range ${pctRange(r.low, r.high)}.`;
      const zero = el("span", "e3-range-zero");
      zero.style.left = at(0);
      track.append(zero);
      if (r.low != null && r.high != null) {
        const bar = el("span", "e3-range-bar");
        bar.style.left = at(r.low);
        bar.style.width = `calc(${at(r.high)} - ${at(r.low)})`;
        bar.style.setProperty("--c", r.color);
        track.append(bar);
      }
      if (r.roi != null) {
        const dot = el("span", "e3-range-dot");
        dot.style.left = at(r.roi);
        dot.style.setProperty("--c", r.color);
        track.append(dot);
      }
      row.append(head, track);
      plot.append(row);
    }

    const axis = el("div", "e3-range-axis");
    const zeroShare = (0 - lo) / (hi - lo);
    const addTick = (v, text, cls) => {
      const tick = el("span", `e3-range-tick ${cls || ""}`.trim(), text);
      tick.style.left = at(v);
      axis.append(tick);
    };
    if (zeroShare > 0.18) addTick(lo, fmtPct(lo, true).replace(".0", ""), "start");
    addTick(0, "Break-even", "zero");
    if (zeroShare < 0.82) addTick(hi, fmtPct(hi, true).replace(".0", ""), "end");
    plot.append(axis);
    host.append(plot);

    const kept = rows[0];
    let verdict;
    if (kept.low == null || kept.high == null) verdict = "Too few settled bets to draw a range for the kept bets yet.";
    else if (kept.low > 0) verdict = "The kept bets' range sits entirely above break-even, so their profit is unlikely to be luck.";
    else if (kept.high < 0) verdict = "The kept bets' range sits entirely below break-even: they are losing money.";
    else verdict = "The kept bets' range still crosses break-even, so the profit isn't proven yet. More settled bets will narrow it.";
    verdictHost.textContent = verdict;
  };

  const renderOrderOutcomes = (host, counts) => {
    const total = Object.values(counts || {}).reduce((a, b) => a + Number(b || 0), 0);
    const share = (n) => (total ? ` · ${Math.round((100 * n) / total)}%` : "");
    const order = [
      ["filled", "Filled"],
      ["delta_cancelled", "Pulled by filter"],
      ["expired", "Market closed first"],
      ["resting", "Still waiting"],
    ];
    const known = new Set(order.map(([k]) => k));
    const items = order
      .filter(([k]) => counts && counts[k] != null)
      .map(([k, label]) => ({ label, value: Number(counts[k]), display: `${fmtNum(counts[k])}${share(Number(counts[k]))}`, color: palette.sky }));
    for (const [k, n] of Object.entries(counts || {})) {
      if (!known.has(k)) items.push({ label: k.replace(/_/g, " "), value: Number(n), display: `${fmtNum(n)}${share(Number(n))}`, color: palette.sky });
    }
    renderHBarList(host, items);
    const totalHost = $("e3-order-total");
    if (totalHost) totalHost.textContent = total ? `${fmtNum(total)} practice orders placed since the engine started. Not limited to the period above.` : "";
  };

  const coinCard = (title, symbol, m, lines) => {
    const card = el("div", "e3-mini");
    const head = el("div", "e3-mini-head");
    const name = el("div", "e3-mini-name");
    name.append(el("span", "eng-title", title));
    if (symbol) name.append(el("span", "e3-mini-symbol", symbol));
    head.append(name, el("div", `e3-mini-val ${toneCls(m.roi_pct)}`, m.trades ? fmtPct(m.roi_pct, true) : "--"));
    const body = el("div", "e3-mini-body");
    for (const line of lines) body.append(el("div", "eng-detail", line));
    card.append(head, body);
    return card;
  };

  const renderBreakdowns = (cohort) => {
    const byAsset = (cohort.shielded || {}).by_asset || {};
    const ac = $("e3-asset-cards");
    ac.textContent = "";
    for (const sym of ["BTC", "ETH", "SOL"]) {
      const m = byAsset[sym] || {};
      ac.append(
        coinCard(COIN_BY_SYMBOL[sym], sym, m, [
          m.trades ? `${fmtSignedUsd(m.pnl_usd)} on ${fmtUsd(m.staked_usd)} bet` : "No settled bets yet",
          `Won ${fmtNum(m.wins || 0)} of ${fmtNum(m.trades || 0)}${m.trades ? ` (${fmtPct(m.win_rate)})` : ""}`,
          `Likely range ${pctRange(m.ci95_low_pct, m.ci95_high_pct)}`,
        ])
      );
    }

    const bySide = (cohort.shielded || {}).by_side || {};
    const sc = $("e3-side-cards");
    sc.textContent = "";
    for (const [side, title] of [
      ["yes", "Betting Yes"],
      ["no", "Betting No"],
    ]) {
      const m = bySide[side] || {};
      sc.append(
        coinCard(title, null, m, [
          m.trades ? `${fmtSignedUsd(m.pnl_usd)} on ${fmtUsd(m.staked_usd)} bet` : "No settled bets yet",
          `Won ${fmtNum(m.wins || 0)} of ${fmtNum(m.trades || 0)}${m.trades ? ` (${fmtPct(m.win_rate)})` : ""}`,
          `Across ${fmtNum(m.events || 0)} rounds`,
        ])
      );
    }
  };

  const mergedCandles = (e3, pulse) => {
    const baseCandles = dedupeSeries((e3.candles || {})[state.e3Asset] || []);
    const liveBars = pulse && pulse.cf_recent_bars ? pulse.cf_recent_bars[state.e3Asset] || [] : [];
    const merged = new Map(baseCandles.map((b) => [b.time, b]));
    for (const lb of liveBars) {
      const b5 = Math.floor(lb.time / 300) * 300;
      const prev = merged.get(b5);
      if (!prev) merged.set(b5, { ...lb, time: b5 });
      else merged.set(b5, { time: b5, open: prev.open, high: Math.max(prev.high, lb.high), low: Math.min(prev.low, lb.low), close: lb.close });
    }
    return Array.from(merged.values()).sort((a, b) => a.time - b.time);
  };

  const renderOhlc = (bar) => {
    const host = $("leg-e3-candle");
    if (!host) return;
    host.textContent = "";
    if (!bar) return;
    host.append(el("span", "e3-ohlc-lead", "Last 5 minutes"));
    for (const [label, value] of [
      ["Open", bar.open],
      ["High", bar.high],
      ["Low", bar.low],
      ["Close", bar.close],
    ]) {
      const item = el("span", "e3-ohlc-item");
      item.append(el("span", "leg-label", label), el("span", "leg-val", fmtPrice(value)));
      host.append(item);
    }
  };

  const renderLiveMarket = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const pulse = state.pulse || snap.pulse;
    const e3 = snap.sbe.engine3_crypto || {};
    const coin = COINS[state.e3Asset] || { symbol: state.e3Asset, name: state.e3Asset };

    $("e3-candle-title").textContent = `${coin.name} price`;
    const liveTick = pulse && pulse.cf_latest ? pulse.cf_latest[state.e3Asset] : null;
    $("e3-live-px").textContent = liveTick ? fmtPrice(liveTick.price) : "--";
    $("e3-live").hidden = !liveTick;
    const stopped = liveTick && feedStoppedFor(liveTick.ts, pulse);
    $("e3-live-label").textContent = stopped ? `${stopped} ago` : "Now";
    $("e3-live-dot").className = stopped ? "dot dot-dim" : "dot dot-good dot-live";

    const candles = mergedCandles(e3, pulse);
    toggleChart("chart-e3-candle", "e3-candle-empty", candles.length > 0);
    const cc = ensureChart(
      "chart-e3-candle",
      (chart) => ({
        candles: chart.addCandlestickSeries({
          upColor: palette.good,
          downColor: palette.bad,
          borderVisible: false,
          wickUpColor: withAlpha(palette.good, 0.45),
          wickDownColor: withAlpha(palette.bad, 0.45),
          priceLineVisible: true,
          priceLineStyle: 1,
          priceLineWidth: 1,
          priceLineColor: withAlpha(palette.muted, 0.5),
          priceFormat: customFormat(fmtAxisUsd),
        }),
      }),
      300
    );
    if (cc && candles.length) {
      cc.series.candles.setData(candles);
      if (!cc.fitted) {
        cc.chart.timeScale().fitContent();
        cc.fitted = true;
      }
    }
    renderOhlc(candles.length ? candles[candles.length - 1] : null);
  };

  const renderVol = (e3) => {
    const coin = COINS[state.e3Asset] || { name: state.e3Asset };
    $("e3-vol-title").textContent = `How much ${coin.name} swings`;
    const volData = dedupeSeries((e3.vol_series || {})[state.e3Asset] || []);
    toggleChart("chart-e3-vol", "e3-vol-empty", volData.length > 0);
    const cv = ensureChart(
      "chart-e3-vol",
      (chart) => ({
        iv: chart.addLineSeries(PM.lineSeriesOptions(palette.estimate, { priceFormat: customFormat((v) => `${Math.round(v)}%`, 0.1) })),
        rv: chart.addLineSeries(PM.lineSeriesOptions(palette.teal, { priceFormat: customFormat((v) => `${Math.round(v)}%`, 0.1) })),
      }),
      300
    );
    const legend = $("leg-e3-vol");
    if (!volData.length) {
      if (legend) legend.textContent = "";
      return;
    }
    if (cv) {
      cv.series.iv.setData(volData.map((p) => ({ time: p.time, value: p.iv })));
      cv.series.rv.setData(volData.map((p) => ({ time: p.time, value: p.rv })));
      if (!cv.fitted) {
        cv.chart.timeScale().fitContent();
        cv.fitted = true;
      }
    }
    const lastV = volData[volData.length - 1];
    renderLegend("leg-e3-vol", [
      { label: "Swings priced in", value: `${lastV.iv}%`, color: palette.estimate },
      { label: "Swings seen", value: `${lastV.rv}%`, color: palette.teal },
    ]);
    const gapItem = el("span", "leg-item");
    const gapLabel = el("span", "leg-label e3-gap-label");
    gapLabel.append(el("span", null, "Gap"), explain(EXPLAIN.vrp, "Gap between swings priced in and seen"));
    gapItem.append(gapLabel, el("span", "leg-val", fmtPts(lastV.spread)));
    legend.append(gapItem);
  };

  const renderPnl = (cohort, sh, gh) => {
    const sCurve = dedupeSeries((cohort.shielded || {}).pnl_curve || []);
    const gCurve = dedupeSeries((cohort.ghost || {}).pnl_curve || []);
    const hasData = sCurve.length > 0 || gCurve.length > 0;
    toggleChart("chart-e3-pnl", "e3-pnl-empty", hasData);
    const cp = ensureChart(
      "chart-e3-pnl",
      (chart) => ({
        shield: chart.addAreaSeries(PM.areaSeriesOptions(palette.good, { priceFormat: customFormat(fmtAxisPnl) })),
        ghost: chart.addLineSeries(PM.lineSeriesOptions(palette.bad, { dashed: true, priceFormat: customFormat(fmtAxisPnl) })),
      }),
      340
    );
    if (cp && hasData) {
      cp.series.shield.setData(sCurve);
      cp.series.ghost.setData(gCurve);
      if (cp.fittedCohort !== state.e3Cohort) {
        cp.chart.timeScale().fitContent();
        cp.fittedCohort = state.e3Cohort;
      }
    }
    renderLegend("leg-e3-pnl", [
      { label: "Bets we kept", value: `${fmtSignedUsd(sh.pnl_usd)} (${fmtPct(sh.roi_pct, true)})`, color: palette.good, tone: toneCls(sh.pnl_usd) },
      { label: "Pulled bets, if we had left them", value: `${fmtSignedUsd(gh.pnl_usd)} (${fmtPct(gh.roi_pct, true)})`, color: palette.bad, tone: toneCls(gh.pnl_usd), dashed: true },
    ]);
  };

  const sideWord = (side) => (side === "yes" ? "Yes" : side === "no" ? "No" : String(side || "--"));

  const fillResultBadge = (f) =>
    f.won === true ? badge("Won", "good") : f.won === false ? badge("Lost", "bad") : badge("Not settled", "neutral");

  const phoneCard = ({ title, right, rightCls, lines, aside, foot }) => {
    const card = el("div", "e3-card");
    const top = el("div", "e3-card-row");
    top.append(el("span", "ticker e3-card-title", title), right instanceof Node ? right : el("span", `e3-card-right ${rightCls || ""}`.trim(), right));
    card.append(top);
    lines.forEach((line, idx) => {
      const row = el("div", "e3-card-row");
      row.append(el("span", "e3-card-detail", line));
      if (idx === 0 && aside) row.append(aside);
      card.append(row);
    });
    if (foot) card.append(el("div", "e3-card-foot", foot));
    return card;
  };

  const tableWithPhoneCards = (table, cards) => {
    if (!cards.length) return table;
    table.classList.add("e3-wide");
    const list = el("div", "e3-cards");
    list.append(...cards);
    const both = document.createDocumentFragment();
    both.append(table, list);
    return both;
  };

  const renderSignals = (e3) => {
    const signals = e3.recent_signals || [];
    const statusOf = (r) => SIGNAL_STATUS[r.status] || { text: String(r.status || "--").replace(/_/g, " "), kind: "neutral" };
    const swingsText = (r) => `${r.iv_pct != null ? `${r.iv_pct}%` : "--"} / ${r.rv_pct != null ? `${r.rv_pct}%` : "--"}`;
    const closesIn = (r) => {
      if (r.tau_min == null) return "--";
      const left = r.ts + r.tau_min * 60 - Date.now() / 1000;
      return left > 0 ? fmtDuration(left) : "Closed";
    };
    const pullAt = (r) => (r.delta_cancel_usd != null ? fmtUsd(r.delta_cancel_usd) : "--");
    keepScroll($("e3-signals-table"), () =>
      tableWithPhoneCards(
        buildTable(
          [
            { label: "Market" },
            { label: "Bet" },
            { label: "Coin price", num: true },
            { label: "Line", num: true, explain: EXPLAIN.line },
            { label: "Closes in", num: true },
            { label: "Our odds", num: true, explain: EXPLAIN.odds },
            { label: "Kalshi's price", num: true, explain: EXPLAIN.kalshi },
            { label: "Mispricing", num: true, explain: EXPLAIN.mispricing },
            { label: "Swings priced in / seen", num: true, explain: EXPLAIN.swings },
            { label: "Pull if it moves", num: true, explain: EXPLAIN.pull },
            { label: "Status" },
          ],
          signals.map((r) => {
            const status = statusOf(r);
            return [
              { node: marketCell(r.ticker, `Placed ${fmtTs(r.ts)}`) },
              sideWord(r.side),
              fmtPrice(r.spot),
              fmtPrice(r.strike),
              closesIn(r),
              fmtOdds(r.fair_prob),
              fmtBidAsk(r.market_bid, r.market_ask),
              fmtMispricing(r.edge),
              swingsText(r),
              pullAt(r),
              badge(status.text, status.kind),
            ];
          }),
          "The bot hasn't placed any practice crypto orders yet."
        ),
        signals.map((r) => {
          const status = statusOf(r);
          return phoneCard({
            title: r.ticker,
            right: badge(status.text, status.kind),
            lines: [
              `Bet ${sideWord(r.side)} · line ${fmtPrice(r.strike)} · coin at ${fmtPrice(r.spot)}`,
              `Our odds ${fmtOdds(r.fair_prob)} vs Kalshi ${fmtBidAsk(r.market_bid, r.market_ask)} · ${fmtMispricing(r.edge)}`,
              `Swings priced in / seen ${swingsText(r)} · pull if it moves ${pullAt(r)}`,
            ],
            foot: `Placed ${fmtTs(r.ts)} · ${closesIn(r) === "Closed" ? "market closed" : `closes in ${closesIn(r)}`}`,
          });
        })
      )
    );
  };

  const renderFills = (e3) => {
    const fills = e3.recent_fills || [];
    const kindOf = (f) => (f.is_counterfactual ? "Pulled (what-if)" : "Kept");
    const pnlText = (f) => (f.pnl != null ? fmtSignedUsd(f.pnl) : "--");
    keepScroll($("e3-fills-table"), () =>
      tableWithPhoneCards(
        buildTable(
          [
            { label: "Filled" },
            { label: "Market" },
            { label: "Kept or pulled", explain: EXPLAIN.kind },
            { label: "Bet" },
            { label: "Price", num: true, explain: EXPLAIN.price },
            { label: "Contracts", num: true },
            { label: "Result" },
            { label: "Profit", num: true },
          ],
          fills.map((f) => [
            fmtTs(f.fill_ts),
            { text: f.ticker, cls: "ticker" },
            f.is_counterfactual ? { text: kindOf(f), cls: "e3-dim" } : kindOf(f),
            sideWord(f.side),
            fmtCentsPlain(f.price),
            f.contracts != null ? fmtNum(f.contracts) : "--",
            fillResultBadge(f),
            { text: pnlText(f), cls: toneCls(f.pnl) },
          ]),
          "No practice crypto fills yet."
        ),
        fills.map((f) =>
          phoneCard({
            title: f.ticker,
            right: pnlText(f),
            rightCls: toneCls(f.pnl),
            lines: [`${sideWord(f.side)} at ${fmtCentsPlain(f.price)} · ${f.contracts != null ? fmtNum(f.contracts) : "--"} contracts · ${kindOf(f)}`],
            aside: fillResultBadge(f),
            foot: `Filled ${fmtTs(f.fill_ts)}`,
          })
        )
      )
    );
  };

  const renderEngine3 = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const e3 = snap.sbe.engine3_crypto || {};
    const cohort = (e3.cohorts || {})[state.e3Cohort] || {};
    const sh = (cohort.shielded || {}).summary || {};
    const gh = (cohort.ghost || {}).summary || {};
    const sinceText = fmtSince(cohort.min_ts);

    $("e3-cohort-sub").textContent = `Counting bets since ${sinceText}`;

    renderLead($("e3-lead"), sh, gh);
    renderKpis($("e3-kpis"), sh, gh);
    renderPnl(cohort, sh, gh);
    renderRangePlot(
      $("e3-ci-plot"),
      [
        { label: "Bets we kept", count: `${fmtNum(sh.trades || 0)} bets`, roi: sh.trades ? sh.roi_pct : null, low: sh.ci95_low_pct, high: sh.ci95_high_pct, color: palette.good },
        { label: "Pulled bets", count: `${fmtNum(gh.trades || 0)} bets`, roi: gh.trades ? gh.roi_pct : null, low: gh.ci95_low_pct, high: gh.ci95_high_pct, color: palette.bad },
      ],
      $("e3-ci-verdict")
    );
    renderOrderOutcomes($("e3-order-outcomes"), e3.signal_status_counts);
    renderBreakdowns(cohort);
    renderLiveMarket();
    renderVol(e3);
    renderFills(e3);
    renderSignals(e3);
  };

  const wireEngine3 = () => {
    for (const btn of document.querySelectorAll("#e3-asset-seg .seg-btn")) {
      btn.addEventListener("click", () => {
        state.e3Asset = btn.dataset.asset;
        syncSeg("e3-asset-seg", "asset", state.e3Asset);
        if (state.charts["chart-e3-candle"]) state.charts["chart-e3-candle"].fitted = false;
        if (state.charts["chart-e3-vol"]) state.charts["chart-e3-vol"].fitted = false;
        renderEngine3();
      });
    }

    for (const btn of document.querySelectorAll("#e3-cohort-seg .seg-btn")) {
      btn.addEventListener("click", () => {
        state.e3Cohort = btn.dataset.cohort;
        syncSeg("e3-cohort-seg", "cohort", state.e3Cohort);
        renderEngine3();
      });
    }

    const cohortExplain = $("e3-cohort-explain");
    if (cohortExplain && !cohortExplain.childElementCount) cohortExplain.append(explain(EXPLAIN.cohorts, "Which bets to count"));
    const ciExplain = $("e3-ci-explain");
    if (ciExplain && !ciExplain.childElementCount) ciExplain.append(explain(EXPLAIN.range, "How sure are we"));
    const swingExplain = $("e3-vol-explain");
    if (swingExplain && !swingExplain.childElementCount) swingExplain.append(explain(EXPLAIN.swings, "Swings"));
  };

  PM.registerView("engine3", { render: renderEngine3, onPulse: renderLiveMarket, wire: wireEngine3 });
})();
