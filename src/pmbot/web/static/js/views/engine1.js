(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtUsd, fmtSignedUsd, fmtCents, fmtNum, fmtTs, toneCls, badge, dedupeSeries, filterByTimeframe, ensureChart, renderLegend, makeKpi, buildTable, renderHBarList, syncSeg, wireTimeframeSeg } = PM;

  const renderEngine1 = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const e1 = snap.sbe.engine1_lip || {};

    const kpis = $("e1-kpis");
    kpis.textContent = "";
    kpis.append(
      makeKpi("All-Time Accrued", fmtUsd(e1.total_accrued_est_usd), `Pace ${fmtUsd(e1.pace_est_usd_day)}/day · ${e1.uptime_hours || 0}h soak`, {
        badgeText: "ESTIMATE",
        badgeKind: "est",
        tone: "up",
        accent: "var(--warning)",
      }),
      makeKpi("Markets ≥ $1.00 Floor", `${e1.payable_markets_count || 0} / ${e1.total_markets_count || 0}`, `Payable subtotal ${fmtUsd(e1.payable_subtotal_est_usd)} est.`, {
        badgeText: "PAYABLE FLOOR",
        badgeKind: "est",
        tone: "up",
        accent: "var(--good)",
      }),
      makeKpi("Real Fill MTM", fmtSignedUsd(e1.real_fills_mtm_usd), `${e1.real_fills_count || 0} fills · ${fmtUsd(e1.real_fills_notional_usd)} notional`, {
        badgeText: "LIVE MARKS",
        badgeKind: "live",
        tone: toneCls(e1.real_fills_mtm_usd),
        accent: "var(--error)",
      }),
      makeKpi("Net (≥$1 Only)", fmtSignedUsd(e1.net_payable_only_est_usd), `All-in net ${fmtSignedUsd(e1.net_all_in_est_usd)} est.`, {
        badgeText: "ESTIMATE",
        badgeKind: "est",
        tone: toneCls(e1.net_payable_only_est_usd),
        accent: "var(--violet)",
      }),
      makeKpi("Shield Dodged MTM", fmtSignedUsd(e1.counterfactual_mtm_avoided_usd), `${e1.counterfactual_saves_count || 0} counterfactual saves (${fmtUsd(e1.counterfactual_notional_usd)})`, {
        badgeText: "COUNTERFACTUAL",
        badgeKind: "sim",
        tone: "up",
        accent: "var(--lilac)",
      })
    );

    const curve = filterByTimeframe(dedupeSeries(e1.curve || []), state.tf["e1-main"]);
    const ch = ensureChart(
      "chart-e1-main",
      (chart) => ({
        acc: chart.addAreaSeries({
          lineColor: "#f59e0b",
          topColor: "rgba(245, 158, 11, 0.25)",
          bottomColor: "rgba(245, 158, 11, 0.01)",
          lineWidth: 2,
        }),
        net: chart.addLineSeries({ color: "#26a69a", lineWidth: 2.3 }),
        mtm: chart.addLineSeries({ color: "#f23645", lineWidth: 1.6, lineStyle: 2 }),
      }),
      330
    );
    if (ch && curve.length) {
      ch.series.acc.setData(curve.map((p) => ({ time: p.time, value: p.accrued_est })));
      ch.series.net.setData(curve.map((p) => ({ time: p.time, value: p.net_est })));
      ch.series.mtm.setData(curve.map((p) => ({ time: p.time, value: p.fill_mtm })));
      if (!ch.fitted) {
        ch.chart.timeScale().fitContent();
        ch.fitted = true;
      }
      const last = curve[curve.length - 1];
      renderLegend("leg-e1-main", [
        { label: "Exact-Second Accrued Est.", value: fmtUsd(last.accrued_est), color: "#f59e0b" },
        { label: "Net P&L (Est.)", value: fmtSignedUsd(last.net_est), color: "#26a69a" },
        { label: "Cumulative Real Fill MTM", value: fmtSignedUsd(last.fill_mtm), color: "#f23645" },
      ]);
    }

    const fb = $("e1-floor-board");
    fb.textContent = "";
    const mkts = (e1.markets || []).filter((m) => {
      if (state.e1Filter === "payable") return m.payable;
      if (state.e1Filter === "accruing") return !m.payable;
      return true;
    });
    if (!mkts.length) {
      fb.append(el("div", "empty-state", "No markets match this filter."));
    } else {
      for (const m of mkts) {
        const row = el("div", "floor-row");
        const top = el("div", "floor-top");
        const left = el("div", null);
        left.append(el("span", "floor-ticker", m.ticker));
        if (m.active) left.append(document.createTextNode(" "), badge("QUOTING", "live"));
        const right = el("div", "mono");
        right.append(
          el("span", m.payable ? "up" : "neutral", fmtUsd(m.accrued_usd)),
          document.createTextNode(" "),
          badge(m.payable ? "≥$1 PAYABLE" : `${m.pct_of_floor}%`, m.payable ? "pass" : "est")
        );
        top.append(left, right);
        const track = el("div", "bar-track");
        const fill = el("div", `bar-fill ${m.payable ? "payable" : "accruing"}`);
        fill.style.width = `${Math.max(2, m.pct_of_floor)}%`;
        track.append(fill);
        row.append(top, track);
        fb.append(row);
      }
    }

    const shSum = $("e1-shield-summary");
    shSum.textContent = "";
    const pair = el("div", "shield-pair");
    const realBox = el("div", "shield-box");
    realBox.append(
      el("div", "kpi-label", "Real Shielded Fills"),
      el("div", `eng-metric ${toneCls(e1.real_fills_mtm_usd)}`, fmtSignedUsd(e1.real_fills_mtm_usd)),
      el("div", "kpi-sub", `${e1.real_fills_count || 0} fills · ${fmtUsd(e1.real_fills_notional_usd)} notional`)
    );
    const ghostBox = el("div", "shield-box");
    ghostBox.append(
      el("div", "kpi-label", "Dodged Counterfactual Fills"),
      el("div", "eng-metric up", `${fmtSignedUsd(e1.counterfactual_mtm_avoided_usd)} avoided`),
      el("div", "kpi-sub", `${e1.counterfactual_saves_count || 0} cancels saved · ${fmtUsd(e1.counterfactual_notional_usd)} notional`)
    );
    pair.append(realBox, ghostBox);
    shSum.append(pair);

    renderHBarList(
      $("e1-shield-bars"),
      (e1.shield_cancels || []).map((c) => ({ label: c.reason, value: c.count })),
      "blue"
    );

    const qtHost = $("e1-quotes-table");
    qtHost.textContent = "";
    qtHost.append(
      buildTable(
        [
          { label: "Ticker" },
          { label: "Side" },
          { label: "Bid", num: true },
          { label: "Qty", num: true },
          { label: "At Risk", num: true },
          { label: "Queue", num: true },
          { label: "Pool/d", num: true },
        ],
        (e1.active_quotes || []).map((q) => [
          { text: q.ticker, cls: "mono" },
          q.closing ? badge("CLOSE", "sim") : badge(q.side.toUpperCase(), q.side === "yes" ? "pass" : "halt"),
          fmtCents(q.price),
          fmtNum(q.contracts),
          fmtUsd(q.at_risk),
          fmtNum(q.initial_queue),
          fmtUsd(q.reward_day, 0),
        ]),
        "No active shadow LP quotes."
      )
    );

    const ftHost = $("e1-fills-table");
    ftHost.textContent = "";
    ftHost.append(
      buildTable(
        [
          { label: "Time" },
          { label: "Type" },
          { label: "Ticker" },
          { label: "Side" },
          { label: "Px", num: true },
          { label: "Mark", num: true },
          { label: "MTM", num: true },
        ],
        (e1.fills || []).map((f) => [
          { text: fmtTs(f.fill_ts), cls: "mono" },
          f.is_counterfactual ? badge(f.shield_reason || "SAVED", "sim") : badge("REAL FILL", "halt"),
          { text: f.ticker, cls: "mono" },
          f.side.toUpperCase(),
          fmtCents(f.price),
          f.mark_side != null ? fmtCents(f.mark_side) : "--",
          { text: fmtSignedUsd(f.mtm_usd), cls: toneCls(f.mtm_usd) },
        ]),
        "No LP fills recorded yet."
      )
    );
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
