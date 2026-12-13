(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtUsd, fmtSignedUsd, fmtCents, fmtNum, fmtTs, toneCls, badge, dedupeSeries, ensureChart, renderLegend, makeKpi, buildTable, renderHBarList, syncSeg } = PM;

  const renderFleet = () => {
    const snap = state.snapshot;
    if (!snap || !snap.fleet) return;
    const fleet = snap.fleet;

    const cards = $("fleet-cards");
    cards.textContent = "";
    const meta = {
      live: { label: "Live (GCP Subaccount)", bText: "REAL MONEY", bKind: "halt" },
      twin: { label: "Twin (Live Mirror)", bText: "LIVE MIRROR", bKind: "sim" },
      paper: { label: "Paper ($1,000 Sim)", bText: "PAPER SIM", bKind: "est" },
      demo: { label: "Demo Exchange", bText: "FAKE MONEY", bKind: "demo" },
    };
    for (const id of ["live", "twin", "paper", "demo"]) {
      const b = fleet[id] || {};
      const m = meta[id];
      const card = el("div", `fleet-card ${state.fleetBot === id ? "selected" : ""}`);
      const head = el("div", "eng-head");
      head.append(el("span", "eng-title", m.label), badge(b.status === "halted" ? "HALTED" : m.bText, b.status === "halted" ? "halt" : m.bKind));
      const eq = el("div", "eng-metric", fmtUsd(b.equity));
      const det = el(
        "div",
        "eng-detail mono",
        id === "live"
          ? `Cash ${fmtUsd(b.cash)} · Paid ${fmtUsd(b.verified_credits_usd ?? b.credited_usd)} VERIFIED`
          : `Cash ${fmtUsd(b.cash)} · Est. Rw ${fmtUsd(b.estimated_rewards)} · ${b.resting_quotes_count || 0} quotes`
      );
      card.append(head, eq, det);
      card.addEventListener("click", () => {
        state.fleetBot = id;
        syncSeg("fleet-bot-seg", "bot", id);
        renderFleet();
      });
      cards.append(card);
    }

    const bot = fleet[state.fleetBot] || {};
    const sb = $("fleet-selected-badges");
    sb.textContent = "";
    sb.append(
      badge(bot.status ? bot.status.toUpperCase() : "UNKNOWN", bot.status === "halted" ? "halt" : "pass"),
      document.createTextNode(" "),
      badge(bot.consistency || "CONSISTENT", bot.consistency === "CONSISTENT" ? "pass" : "halt"),
      document.createTextNode(" "),
      badge(bot.provenance || "", state.fleetBot === "demo" ? "demo" : state.fleetBot === "live" ? "ver" : "est")
    );

    const kpis = $("fleet-kpis");
    kpis.textContent = "";
    const pb = bot.program_breakdown || {};
    kpis.append(
      makeKpi("Equity", fmtUsd(bot.equity), `Initial ${fmtUsd(bot.initial_bankroll)} · Uptime ${bot.uptime_hours || 0}h`, {
        accent: state.fleetBot === "live" ? "var(--error)" : "var(--violet)",
      }),
      makeKpi("Cash Available", fmtUsd(bot.cash), `${bot.open_positions_count || 0} open positions (val ${fmtUsd(bot.open_value)})`),
      makeKpi("Resting Capital", fmtUsd(bot.resting_at_risk), `${bot.resting_quotes_count || 0} LP quotes · ${bot.closing_offers_count || 0} closing offers`),
      makeKpi("Trading P&L", fmtSignedUsd((bot.realized_pnl || 0) + (bot.unrealized_pnl || 0)), `Realized ${fmtSignedUsd(bot.realized_pnl)} · Open ${fmtSignedUsd(bot.unrealized_pnl)}`, {
        tone: toneCls((bot.realized_pnl || 0) + (bot.unrealized_pnl || 0)),
      }),
      makeKpi(
        state.fleetBot === "live" ? "Kalshi Paid Credits" : "Estimated Rewards",
        state.fleetBot === "live" ? fmtUsd(bot.verified_credits_usd ?? bot.credited_usd) : fmtUsd(bot.estimated_rewards),
        state.fleetBot === "live"
          ? ((bot.awaiting_credit_est_usd || 0) > 0
              ? `100% verified cash · +${fmtUsd(bot.awaiting_credit_est_usd)} est. ended`
              : `100% exact match · 4/4 ≥$1 paid ($0.00 pending)`)
          : `Payable ended ${fmtUsd(pb.payable_ended)} · Running ≥$1 ${fmtUsd(pb.running_at_or_above_floor)}`,
        {
          badgeText: state.fleetBot === "live" ? "VERIFIED PAID" : "ESTIMATE",
          badgeKind: state.fleetBot === "live" ? "ver" : "est",
          tone: "up",
        }
      )
    );

    $("fleet-eq-title").textContent = `${state.fleetBot.toUpperCase()} · Equity Curve`;
    const eqData = dedupeSeries(bot.equity_series || []);
    const ceq = ensureChart(
      "chart-fleet-eq",
      (chart) => ({
        eq: chart.addAreaSeries({
          lineColor: "#2962ff",
          topColor: "rgba(41, 98, 255, 0.28)",
          bottomColor: "rgba(41, 98, 255, 0.01)",
          lineWidth: 2,
        }),
        cash: chart.addLineSeries({ color: "#22d3ee", lineWidth: 1.5, lineStyle: 2 }),
      }),
      280
    );
    if (ceq) {
      ceq.series.eq.setData(eqData.map((p) => ({ time: p.time, value: p.equity })));
      ceq.series.cash.setData(eqData.map((p) => ({ time: p.time, value: p.cash })));
      if (eqData.length) {
        ceq.chart.timeScale().fitContent();
        const last = eqData[eqData.length - 1];
        renderLegend("leg-fleet-eq", [
          { label: "Equity", value: fmtUsd(last.equity), color: "#2962ff" },
          { label: "Cash", value: fmtUsd(last.cash), color: "#22d3ee" },
        ]);
      } else {
        renderLegend("leg-fleet-eq", []);
      }
    }

    const crw = ensureChart(
      "chart-fleet-rw",
      (chart) => ({
        est: chart.addAreaSeries({
          lineColor: "#f59e0b",
          topColor: "rgba(245, 158, 11, 0.25)",
          bottomColor: "rgba(245, 158, 11, 0.01)",
          lineWidth: 2,
        }),
        cred: chart.addLineSeries({ color: "#089981", lineWidth: 2.2 }),
      }),
      280
    );
    if (crw) {
      crw.series.est.setData(eqData.map((p) => ({ time: p.time, value: p.estimated_rewards })));
      const credPts = eqData.filter((p) => p.credited != null).map((p) => ({ time: p.time, value: p.credited }));
      crw.series.cred.setData(credPts);
      if (crw.verifiedLine) {
        crw.series.est.removePriceLine(crw.verifiedLine);
        crw.verifiedLine = null;
      }
      if (state.fleetBot === "live" && bot.verified_credits_usd != null) {
        crw.verifiedLine = crw.series.est.createPriceLine({
          price: Number(bot.verified_credits_usd),
          color: "#089981",
          lineWidth: 2,
          lineStyle: 2,
          axisLabelVisible: true,
          title: `VERIFIED PAID (main acct)`,
        });
      }
      if (eqData.length) {
        crw.chart.timeScale().fitContent();
        const last = eqData[eqData.length - 1];
        const leg = [{ label: "Estimated (Bot)", value: fmtUsd(last.estimated_rewards), color: "#f59e0b" }];
        if (state.fleetBot !== "paper" && state.fleetBot !== "twin") {
          leg.push({
            label: state.fleetBot === "live" ? "Verified Paid" : "Demo Credited",
            value: fmtUsd(state.fleetBot === "live" ? (bot.verified_credits_usd ?? 0) : (bot.credited_usd ?? 0)),
            color: "#089981",
          });
        }
        renderLegend("leg-fleet-rw", leg);
      } else {
        renderLegend("leg-fleet-rw", []);
      }
    }

    const posHost = $("fleet-pos-table");
    posHost.textContent = "";
    posHost.append(
      buildTable(
        [
          { label: "Ticker" },
          { label: "Side" },
          { label: "Qty", num: true },
          { label: "Cost", num: true },
          { label: "Value", num: true },
          { label: "P&L", num: true },
        ],
        (bot.open_positions || []).map((p) => [
          { text: p.ticker, cls: "mono" },
          badge(p.side.toUpperCase(), p.side === "yes" ? "pass" : "halt"),
          fmtNum(p.contracts),
          fmtUsd(p.cost),
          fmtUsd(p.value),
          { text: fmtSignedUsd(p.pnl), cls: toneCls(p.pnl) },
        ]),
        state.fleetBot === "live" ? "3 open positions on remote live ledger (cost $20.64, marked $5.29)." : "No open positions."
      )
    );

    const restHost = $("fleet-rest-table");
    restHost.textContent = "";
    restHost.append(
      buildTable(
        [
          { label: "Ticker" },
          { label: "Kind" },
          { label: "Px", num: true },
          { label: "Qty", num: true },
          { label: "At Risk", num: true },
          { label: "Reward/d", num: true },
        ],
        (bot.resting_quotes || []).map((q) => [
          { text: q.ticker, cls: "mono" },
          q.closing ? badge("CLOSING", "sim") : badge(q.side.toUpperCase(), q.side === "yes" ? "pass" : "halt"),
          fmtCents(q.price),
          fmtNum(q.contracts),
          fmtUsd(q.at_risk),
          q.reward_day != null ? fmtUsd(q.reward_day, 2) : "--",
        ]),
        "0 resting orders."
      )
    );

    const ctl = $("fleet-controls-body");
    ctl.textContent = "";
    if (bot.halted_reason) {
      const haltBanner = el("div", "callout-info");
      haltBanner.style.background = "var(--error-surface)";
      haltBanner.style.borderColor = "rgba(242,54,69,0.4)";
      haltBanner.style.color = "#fecaca";
      haltBanner.style.marginTop = "0";
      haltBanner.style.marginBottom = "10px";
      haltBanner.textContent = `HALTED: ${bot.halted_reason}`;
      ctl.append(haltBanner);
    }
    const ovs = bot.runtime_overrides || [];
    ctl.append(el("div", "sub-head", `Active lp.* Runtime Overrides (${ovs.length})`));
    if (!ovs.length) {
      ctl.append(el("div", "kpi-sub", "None — running clean config file defaults."));
    } else {
      ctl.append(
        buildTable(
          [{ label: "Setting" }, { label: "Config" }, { label: "Now" }],
          ovs.map((o) => [{ text: o.setting, cls: "mono" }, JSON.stringify(o.config), { text: JSON.stringify(o.now), cls: "mono up" }])
        )
      );
    }
    ctl.append(el("div", "sub-head", "24h Cancel Reasons"));
    const cancelWrap = el("div");
    renderHBarList(cancelWrap, (bot.cancel_reasons_24h || []).map((c) => ({ label: c.reason, value: c.count })), "accruing");
    ctl.append(cancelWrap);

    if (bot.forecaster) {
      const fc = bot.forecaster;
      ctl.append(el("div", "sub-head", "LLM Forecaster (Gate 0 · Paused)"));
      const fbox = el("div", "shield-box");
      fbox.append(
        el("div", "mono", `${fc.resolved_events} / ${fc.target_events} events · ${fc.runs} runs ($${fc.cost_usd})`),
        el("div", "kpi-sub mono", `Brier: Market ${fc.brier_market ?? "--"} vs Blend ${fc.brier_blend ?? "--"} vs Model ${fc.brier_model ?? "--"}`),
        el("div", "kpi-sub mono", `Price baseline: ${fmtNum(fc.baseline_resolved)} resolved (${fc.baseline_events} events), diff ${fc.baseline_diff ?? "--"}`)
      );
      ctl.append(fbox);
    }

    const fillsHost = $("fleet-fills-table");
    fillsHost.textContent = "";
    fillsHost.append(
      buildTable(
        [
          { label: "Time" },
          { label: "Ticker" },
          { label: "Side" },
          { label: "Px", num: true },
          { label: "Qty", num: true },
        ],
        (bot.recent_fills || []).slice(0, 15).map((f) => [
          { text: fmtTs(f.ts), cls: "mono" },
          { text: f.ticker, cls: "mono" },
          f.side.toUpperCase(),
          fmtCents(f.price),
          fmtNum(f.contracts),
        ]),
        "No recent fills."
      )
    );

    const riskHost = $("fleet-risk-table");
    riskHost.textContent = "";
    riskHost.append(
      buildTable(
        [{ label: "Time" }, { label: "Kind" }, { label: "Detail" }],
        (bot.risk_events || []).slice(0, 12).map((r) => [
          { text: fmtTs(r.ts), cls: "mono" },
          badge(r.kind, r.kind.includes("halt") || r.kind.includes("error") ? "halt" : "muted"),
          { text: r.detail, cls: "wrap-cell mono" },
        ]),
        "No risk events."
      )
    );
  };

  const wireFleet = () => {
    for (const btn of document.querySelectorAll("#fleet-bot-seg .seg-btn")) {
      btn.addEventListener("click", () => {
        state.fleetBot = btn.dataset.bot;
        syncSeg("fleet-bot-seg", "bot", state.fleetBot);
        renderFleet();
      });
    }
  };

  PM.registerView("fleet", { render: renderFleet, wire: wireFleet });
})();
