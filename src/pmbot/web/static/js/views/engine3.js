(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtUsd, fmtSignedUsd, fmtPct, fmtCents, fmtPrice, fmtTs, toneCls, badge, dedupeSeries, ensureChart, renderLegend, makeKpi, buildTable, syncSeg } = PM;

  const renderBootstrapCIPlot = (host, rows) => {
    host.textContent = "";
    const NS = "http://www.w3.org/2000/svg";
    const W = 560;
    const H = 114;
    const padL = 122;
    const padR = 178;
    const allVals = [0];
    for (const r of rows) {
      if (r.low != null) allVals.push(r.low);
      if (r.high != null) allVals.push(r.high);
      if (r.roi != null) allVals.push(r.roi);
    }
    const lo = Math.min(-20, Math.floor(Math.min(...allVals) / 5) * 5);
    const hi = Math.max(25, Math.ceil(Math.max(...allVals) / 5) * 5);
    const sx = (v) => padL + ((v - lo) / (hi - lo || 1)) * (W - padL - padR);
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.setAttribute("class", "ci-svg");
    const mk = (tag, attrs, text) => {
      const node = document.createElementNS(NS, tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
      if (text != null) node.textContent = String(text);
      svg.append(node);
      return node;
    };
    const x0 = sx(0);
    mk("line", { x1: padL, x2: W - padR, y1: H - 24, y2: H - 24, stroke: "#242b3d", "stroke-width": 1 });
    mk("line", { x1: x0, x2: x0, y1: 12, y2: H - 24, stroke: "#69758d", "stroke-dasharray": "4 3", "stroke-width": 1.2 });
    for (const tick of [lo, 0, hi]) {
      const xt = sx(tick);
      mk("text", { x: xt, y: H - 8, "text-anchor": "middle", fill: "#69758d", "font-size": 10, "font-family": "ui-monospace,monospace" }, `${tick > 0 ? "+" : ""}${tick}%`);
    }
    rows.forEach((r, idx) => {
      const y = 32 + idx * 36;
      mk("text", { x: 4, y: y + 4, fill: "#cbd5e1", "font-size": 11.5, "font-weight": 600 }, r.label);
      if (r.low != null && r.high != null) {
        mk("line", { x1: sx(r.low), x2: sx(r.high), y1: y, y2: y, stroke: r.color, "stroke-width": 5, "stroke-linecap": "round", opacity: 0.4 });
        mk("line", { x1: sx(r.low), x2: sx(r.low), y1: y - 7, y2: y + 7, stroke: r.color, "stroke-width": 2 });
        mk("line", { x1: sx(r.high), x2: sx(r.high), y1: y - 7, y2: y + 7, stroke: r.color, "stroke-width": 2 });
      }
      if (r.roi != null) {
        mk("circle", { cx: sx(r.roi), cy: y, r: 5, fill: r.color, stroke: "#131722", "stroke-width": 2 });
        const lbl = `${r.roi > 0 ? "+" : ""}${r.roi.toFixed(1)}% [${r.low ?? "--"}, ${r.high ?? "--"}]%`;
        mk("text", { x: W - 4, y: y + 4, "text-anchor": "end", fill: r.color, "font-size": 11, "font-weight": 700, "font-family": "ui-monospace,monospace" }, lbl);
      }
    });
    host.append(svg);
  };

  const renderEngine3 = () => {
    const snap = state.snapshot;
    const pulse = state.pulse || (snap && snap.pulse);
    if (!snap || !snap.sbe) return;
    const e3 = snap.sbe.engine3_crypto || {};
    const cohort = (e3.cohorts || {})[state.e3Cohort] || {};
    const sh = (cohort.shielded || {}).summary || {};
    const gh = (cohort.ghost || {}).summary || {};

    const assetNames = { BRTI: "BTC", ETHUSD_RTI: "ETH", SOLUSD_RTI: "SOL" };
    const sym = assetNames[state.e3Asset] || state.e3Asset;
    $("e3-candle-title").textContent = `${sym} (${state.e3Asset}) · CF Benchmarks 5 Hz Price Action`;
    $("e3-cohort-sub").textContent = `${cohort.label || ""} · ${e3.maker_fee_assumption || ""}`;

    const liveTick = pulse && pulse.cf_latest ? pulse.cf_latest[state.e3Asset] : null;
    $("e3-live-px").textContent = liveTick ? fmtPrice(liveTick.price) : "--";

    const kpis = $("e3-kpis");
    kpis.textContent = "";
    kpis.append(
      makeKpi("Shielded ROI", fmtPct(sh.roi_pct, true), `${fmtSignedUsd(sh.pnl_usd)} on ${fmtUsd(sh.staked_usd)} staked`, {
        badgeText: sh.statistically_positive ? "95% CI > 0" : "SHADOW",
        badgeKind: sh.statistically_positive ? "pass" : "sim",
        tone: toneCls(sh.roi_pct),
        accent: "var(--good)",
      }),
      makeKpi("Shielded Win Rate", fmtPct(sh.win_rate), `${sh.wins || 0} / ${sh.trades || 0} across ${sh.events || 0} hourly events`, {
        badgeText: "1-PER-TICKER",
        badgeKind: "sim",
        tone: "up",
      }),
      makeKpi("95% Bootstrap CI", sh.ci95_low_pct != null ? `[${sh.ci95_low_pct}%, ${sh.ci95_high_pct}%]` : "--", "Event-clustered 2,000 resamples", {
        badgeText: sh.statistically_positive ? "SIGNIFICANT" : "WIDE",
        badgeKind: sh.statistically_positive ? "pass" : "est",
        tone: sh.statistically_positive ? "up" : "neutral",
      }),
      makeKpi("Unshielded Ghost ROI", fmtPct(gh.roi_pct, true), `${fmtSignedUsd(gh.pnl_usd)} · CI [${gh.ci95_low_pct ?? "--"}%, ${gh.ci95_high_pct ?? "--"}%]`, {
        badgeText: "COUNTERFACTUAL",
        badgeKind: "halt",
        tone: toneCls(gh.roi_pct),
        accent: "var(--error)",
      }),
      makeKpi("Shield Spread (Alpha)", sh.roi_pct != null && gh.roi_pct != null ? fmtPct(sh.roi_pct - gh.roi_pct, true) : "--", "Shielded ROI minus Unshielded Ghost ROI", {
        badgeText: "5Hz DELTA-CANCEL",
        badgeKind: "live",
        tone: "up",
        accent: "var(--info)",
      })
    );

    const baseCandles = dedupeSeries((e3.candles || {})[state.e3Asset] || []);
    const liveBars = pulse && pulse.cf_recent_bars ? pulse.cf_recent_bars[state.e3Asset] || [] : [];
    const mergedMap = new Map(baseCandles.map((b) => [b.time, b]));
    for (const lb of liveBars) {
      const b5 = Math.floor(lb.time / 300) * 300;
      const prev = mergedMap.get(b5);
      if (!prev) mergedMap.set(b5, { ...lb, time: b5 });
      else mergedMap.set(b5, { time: b5, open: prev.open, high: Math.max(prev.high, lb.high), low: Math.min(prev.low, lb.low), close: lb.close });
    }
    const candles = Array.from(mergedMap.values()).sort((a, b) => a.time - b.time);

    const cc = ensureChart(
      "chart-e3-candle",
      (chart) => ({
        candles: chart.addCandlestickSeries({
          upColor: "#089981",
          downColor: "#f23645",
          borderVisible: false,
          wickUpColor: "#26a69a",
          wickDownColor: "#ff5b69",
        }),
      }),
      310
    );
    if (cc && candles.length) {
      cc.series.candles.setData(candles);
      const lastBar = candles[candles.length - 1];
      renderLegend("leg-e3-candle", [
        { label: "O", value: fmtPrice(lastBar.open), color: "#9ba6bc" },
        { label: "H", value: fmtPrice(lastBar.high), color: "#26a69a" },
        { label: "L", value: fmtPrice(lastBar.low), color: "#f23645" },
        { label: "C", value: fmtPrice(lastBar.close), color: "#fff" },
      ]);
      if (!cc.fitted) {
        cc.chart.timeScale().fitContent();
        cc.fitted = true;
      }
    }

    const volData = dedupeSeries((e3.vol_series || {})[state.e3Asset] || []);
    const cv = ensureChart(
      "chart-e3-vol",
      (chart) => ({
        iv: chart.addLineSeries({ color: "#f59e0b", lineWidth: 1.8 }),
        rv: chart.addLineSeries({ color: "#22d3ee", lineWidth: 1.8 }),
      }),
      150
    );
    if (cv && volData.length) {
      cv.series.iv.setData(volData.map((p) => ({ time: p.time, value: p.iv })));
      cv.series.rv.setData(volData.map((p) => ({ time: p.time, value: p.rv })));
      const lastV = volData[volData.length - 1];
      renderLegend("leg-e3-vol", [
        { label: "Implied Vol (IV)", value: `${lastV.iv}%`, color: "#f59e0b" },
        { label: "Realized Vol (RV)", value: `${lastV.rv}%`, color: "#22d3ee" },
        { label: "VRP Spread", value: `${lastV.spread >= 0 ? "+" : ""}${lastV.spread}%`, color: "#26a69a" },
      ]);
      if (!cv.fitted) {
        cv.chart.timeScale().fitContent();
        cv.fitted = true;
      }
    }

    const sCurve = dedupeSeries((cohort.shielded || {}).pnl_curve || []);
    const gCurve = dedupeSeries((cohort.ghost || {}).pnl_curve || []);
    const cp = ensureChart(
      "chart-e3-pnl",
      (chart) => ({
        shield: chart.addAreaSeries({
          lineColor: "#089981",
          topColor: "rgba(8, 153, 129, 0.28)",
          bottomColor: "rgba(8, 153, 129, 0.01)",
          lineWidth: 2.2,
        }),
        ghost: chart.addLineSeries({ color: "#f23645", lineWidth: 1.8, lineStyle: 2 }),
      }),
      260
    );
    if (cp) {
      cp.series.shield.setData(sCurve);
      cp.series.ghost.setData(gCurve);
      cp.chart.timeScale().fitContent();
      renderLegend("leg-e3-pnl", [
        { label: "Real Shielded", value: `${fmtSignedUsd(sh.pnl_usd)} (${fmtPct(sh.roi_pct, true)})`, color: "#089981" },
        { label: "Unshielded Ghost", value: `${fmtSignedUsd(gh.pnl_usd)} (${fmtPct(gh.roi_pct, true)})`, color: "#f23645" },
      ]);
    }

    renderBootstrapCIPlot($("e3-ci-plot"), [
      { label: "Real Shielded", roi: sh.roi_pct, low: sh.ci95_low_pct, high: sh.ci95_high_pct, color: "#26a69a" },
      { label: "Unshielded Ghost", roi: gh.roi_pct, low: gh.ci95_low_pct, high: gh.ci95_high_pct, color: "#f23645" },
    ]);

    const ac = $("e3-asset-cards");
    ac.textContent = "";
    const byAsset = (cohort.shielded || {}).by_asset || {};
    for (const a of ["BTC", "ETH", "SOL"]) {
      const m = byAsset[a] || {};
      const card = el("div", `asset-card ${(m.roi_pct || 0) >= 0 ? "pos" : "neg"}`);
      const top = el("div", "kpi-top");
      top.append(el("span", "eng-title", a), badge(a === "SOL" ? "EXCLUDE DEMO" : "DEMO READY", a === "SOL" ? "halt" : "pass"));
      card.append(
        top,
        el("div", `eng-metric ${toneCls(m.roi_pct)}`, fmtPct(m.roi_pct, true)),
        el("div", "kpi-sub mono", `${fmtSignedUsd(m.pnl_usd)} · ${m.wins || 0}/${m.trades || 0} (${fmtPct(m.win_rate)})`),
        el("div", "kpi-sub mono", `CI [${m.ci95_low_pct ?? "--"}%, ${m.ci95_high_pct ?? "--"}%]`)
      );
      ac.append(card);
    }

    const sc = $("e3-side-cards");
    sc.textContent = "";
    const bySide = (cohort.shielded || {}).by_side || {};
    for (const sd of ["yes", "no"]) {
      const m = bySide[sd] || {};
      const card = el("div", `asset-card ${(m.roi_pct || 0) >= 0 ? "pos" : "neg"}`);
      const top = el("div", "kpi-top");
      top.append(el("span", "eng-title", `${sd.toUpperCase()} Maker`), badge(`${m.events || 0} EVENTS`, "sim"));
      card.append(
        top,
        el("div", `eng-metric ${toneCls(m.roi_pct)}`, fmtPct(m.roi_pct, true)),
        el("div", "kpi-sub mono", `${fmtSignedUsd(m.pnl_usd)} · ${m.wins || 0}/${m.trades || 0} (${fmtPct(m.win_rate)})`),
        el("div", "kpi-sub mono", `Staked ${fmtUsd(m.staked_usd)}`)
      );
      sc.append(card);
    }

    const stHost = $("e3-signals-table");
    stHost.textContent = "";
    stHost.append(
      buildTable(
        [
          { label: "Time" },
          { label: "Ticker" },
          { label: "Side" },
          { label: "Spot", num: true },
          { label: "Strike", num: true },
          { label: "IV/RV", num: true },
          { label: "Edge", num: true },
          { label: "Status" },
        ],
        (e3.recent_signals || []).map((r) => [
          { text: fmtTs(r.ts), cls: "mono" },
          { text: r.ticker, cls: "mono" },
          badge(r.side.toUpperCase(), r.side === "yes" ? "pass" : "halt"),
          fmtPrice(r.spot),
          fmtPrice(r.strike),
          `${r.iv_pct ?? "--"}/${r.rv_pct ?? "--"}%`,
          { text: fmtPct(r.edge * 100, true), cls: toneCls(r.edge) },
          badge(r.status, r.status === "filled" ? "pass" : r.status === "resting" ? "live" : "muted"),
        ]),
        "No crypto VRP signals yet."
      )
    );

    const ftHost = $("e3-fills-table");
    ftHost.textContent = "";
    ftHost.append(
      buildTable(
        [
          { label: "Time" },
          { label: "Type" },
          { label: "Ticker" },
          { label: "Side" },
          { label: "Px", num: true },
          { label: "Result" },
          { label: "P&L", num: true },
        ],
        (e3.recent_fills || []).map((f) => [
          { text: fmtTs(f.fill_ts), cls: "mono" },
          f.is_counterfactual ? badge("GHOST", "muted") : badge("REAL", "sim"),
          { text: f.ticker, cls: "mono" },
          f.side.toUpperCase(),
          fmtCents(f.price),
          badge(f.result.toUpperCase(), f.won === true ? "pass" : f.won === false ? "halt" : "muted"),
          { text: f.pnl != null ? fmtSignedUsd(f.pnl) : "--", cls: toneCls(f.pnl) },
        ]),
        "No crypto fills yet."
      )
    );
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
  };

  PM.registerView("engine3", { render: renderEngine3, onPulse: renderEngine3, wire: wireEngine3 });
})();
