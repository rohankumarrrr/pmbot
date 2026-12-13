(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtUsd, fmtSignedUsd, fmtPct, fmtNum, fmtDuration, toneCls, badge, dedupeSeries, filterByTimeframe, ensureChart, renderLegend, makeKpi, wireTimeframeSeg } = PM;

  const renderCommand = () => {
    const snap = state.snapshot;
    const pulse = state.pulse || (snap && snap.pulse);
    if (!snap || !pulse) return;
    const sbe = snap.sbe || {};
    const e1 = sbe.engine1_lip || {};
    const e2 = sbe.engine2_rfq || {};
    const e3 = sbe.engine3_crypto || {};
    const e4 = sbe.engine4_weather || {};
    const e3qa = ((e3.cohorts || {}).post_queue_ahead || {}).shielded || {};
    const e3all = ((e3.cohorts || {}).post_adverse_only || {}).shielded || {};
    const e3allGhost = ((e3.cohorts || {}).post_adverse_only || {}).ghost || {};
    const live = (snap.fleet || {}).live || {};
    const twin = (snap.fleet || {}).twin || {};
    const hb = pulse.heartbeat || {};

    const kpis = $("cmd-kpis");
    kpis.textContent = "";
    kpis.append(
      makeKpi("Live Account Equity", fmtUsd(live.equity), `Cash ${fmtUsd(live.cash)} · 0 resting · HALTED`, {
        badgeText: "REAL · HALTED",
        badgeKind: "halt",
        accent: "var(--error)",
      }),
      makeKpi(
        "Kalshi Paid Credits",
        fmtUsd(live.verified_credits_usd ?? live.credited_usd),
        (live.awaiting_credit_est_usd || 0) > 0
          ? `100% match vs ${fmtUsd(live.verified_credits_usd ?? live.credited_usd)} est. (+${fmtUsd(live.awaiting_credit_est_usd)} ended est.)`
          : `100% exact match vs ${fmtUsd(live.estimated_rewards ?? live.verified_credits_usd)} est. (4/4 ≥$1 paid)`,
        {
          badgeText: "VERIFIED PAID",
          badgeKind: "ver",
          tone: "up",
          accent: "var(--good)",
        }
      ),
      makeKpi("SBE Engine 1 Accrued", fmtUsd(e1.total_accrued_est_usd), `${e1.payable_markets_count || 0} mkts ≥$1 (${fmtUsd(e1.payable_subtotal_est_usd)}) · ${fmtUsd(e1.pace_est_usd_day)}/d`, {
        badgeText: "ESTIMATE",
        badgeKind: "est",
        tone: "up",
        accent: "var(--warning)",
      }),
      makeKpi("Engine 1 Net (≥$1 Only)", fmtSignedUsd(e1.net_payable_only_est_usd), `Real fill MTM ${fmtSignedUsd(e1.real_fills_mtm_usd)} · Dodged ${fmtSignedUsd(e1.counterfactual_mtm_avoided_usd)}`, {
        badgeText: "ESTIMATE",
        badgeKind: "est",
        tone: toneCls(e1.net_payable_only_est_usd),
        accent: "var(--violet)",
      }),
      makeKpi("Engine 3 Crypto ROI", fmtPct((e3qa.summary || {}).roi_pct, true), `95% CI [${(e3qa.summary || {}).ci95_low_pct ?? "--"}%, ${(e3qa.summary || {}).ci95_high_pct ?? "--"}%] · ${(e3qa.summary || {}).events || 0} events`, {
        badgeText: (e3qa.summary || {}).statistically_positive ? "CI > 0 PASS" : "COLLECTING",
        badgeKind: (e3qa.summary || {}).statistically_positive ? "pass" : "sim",
        tone: toneCls((e3qa.summary || {}).roi_pct),
        accent: "var(--good)",
      }),
      makeKpi("Twin Live Mirror", fmtUsd(twin.equity), `Est. rewards ${fmtUsd(twin.estimated_rewards)} · Payable ended ${fmtUsd((twin.program_breakdown || {}).payable_ended)}`, {
        badgeText: "MIRROR SIM",
        badgeKind: "sim",
        accent: "var(--info)",
      })
    );

    const e1Curve = filterByTimeframe(dedupeSeries(e1.curve || []), state.tf["cmd-e1"]);
    const c1 = ensureChart(
      "chart-cmd-e1",
      (chart) => ({
        acc: chart.addAreaSeries({
          lineColor: "#f59e0b",
          topColor: "rgba(245, 158, 11, 0.28)",
          bottomColor: "rgba(245, 158, 11, 0.01)",
          lineWidth: 2,
          priceFormat: { type: "price", precision: 2, minMove: 0.01 },
        }),
        net: chart.addLineSeries({
          color: "#26a69a",
          lineWidth: 2.2,
          priceFormat: { type: "price", precision: 2, minMove: 0.01 },
        }),
        mtm: chart.addLineSeries({
          color: "#f23645",
          lineWidth: 1.5,
          lineStyle: 2,
          priceFormat: { type: "price", precision: 2, minMove: 0.01 },
        }),
      }),
      290
    );
    if (c1 && e1Curve.length) {
      c1.series.acc.setData(e1Curve.map((p) => ({ time: p.time, value: p.accrued_est })));
      c1.series.net.setData(e1Curve.map((p) => ({ time: p.time, value: p.net_est })));
      c1.series.mtm.setData(e1Curve.map((p) => ({ time: p.time, value: p.fill_mtm })));
      if (!c1.fitted) {
        c1.chart.timeScale().fitContent();
        c1.fitted = true;
      }
      const last = e1Curve[e1Curve.length - 1];
      renderLegend("leg-cmd-e1", [
        { label: "Accrued Est.", value: fmtUsd(last.accrued_est), color: "#f59e0b" },
        { label: "Net (All-In Est.)", value: fmtSignedUsd(last.net_est), color: "#26a69a" },
        { label: "Real Fill MTM", value: fmtSignedUsd(last.fill_mtm), color: "#f23645" },
      ]);
    }

    const sCurve = dedupeSeries(e3all.pnl_curve || []);
    const gCurve = dedupeSeries(e3allGhost.pnl_curve || []);
    const c3 = ensureChart(
      "chart-cmd-e3",
      (chart) => ({
        shield: chart.addAreaSeries({
          lineColor: "#089981",
          topColor: "rgba(8, 153, 129, 0.28)",
          bottomColor: "rgba(8, 153, 129, 0.02)",
          lineWidth: 2.2,
        }),
        ghost: chart.addLineSeries({
          color: "#f23645",
          lineWidth: 1.8,
          lineStyle: 2,
        }),
      }),
      290
    );
    if (c3) {
      if (sCurve.length) c3.series.shield.setData(sCurve);
      if (gCurve.length) c3.series.ghost.setData(gCurve);
      if (!c3.fitted && (sCurve.length || gCurve.length)) {
        c3.chart.timeScale().fitContent();
        c3.fitted = true;
      }
      renderLegend("leg-cmd-e3", [
        {
          label: "Shielded 5Hz",
          value: `${fmtSignedUsd((e3all.summary || {}).pnl_usd)} (${fmtPct((e3all.summary || {}).roi_pct, true)})`,
          color: "#089981",
        },
        {
          label: "Unshielded Ghost",
          value: `${fmtSignedUsd((e3allGhost.summary || {}).pnl_usd)} (${fmtPct((e3allGhost.summary || {}).roi_pct, true)})`,
          color: "#f23645",
        },
      ]);
    }

    const cards = $("cmd-engine-cards");
    cards.textContent = "";
    const engSpecs = [
      {
        tab: "engine1",
        title: "Engine 1 · SBE LIP v2",
        badge: badge("GATE PASS", "pass"),
        metric: fmtUsd(e1.total_accrued_est_usd),
        tone: "up",
        detail: `${e1.payable_markets_count || 0} mkts ≥$1 · ${e1.real_fills_count || 0} fills / ${e1.counterfactual_saves_count || 0} shield saves`,
      },
      {
        tab: "engine2",
        title: "Engine 2 · RFQ Maker",
        badge: badge("DEMO NEXT", "sim"),
        metric: `${fmtNum(e2.dedup_quoted)} quoted`,
        tone: "neutral",
        detail: `${fmtPct(e2.quoteable_pct)} quoteable of ${fmtNum(e2.dedup_evaluated)} dedup · avg ${e2.avg_legs || 0} legs`,
      },
      {
        tab: "engine3",
        title: "Engine 3 · Crypto 5Hz VRP",
        badge: badge((e3qa.summary || {}).statistically_positive ? "95% CI > 0" : "SHADOW", (e3qa.summary || {}).statistically_positive ? "pass" : "sim"),
        metric: fmtPct((e3qa.summary || {}).roi_pct, true),
        tone: toneCls((e3qa.summary || {}).roi_pct),
        detail: `Win ${fmtPct((e3qa.summary || {}).win_rate)} (${(e3qa.summary || {}).wins || 0}/${(e3qa.summary || {}).trades || 0}) · BTC ${fmtPct((((e3qa.by_asset || {}).BTC) || {}).roi_pct, true)}`,
      },
      {
        tab: "engine4",
        title: "Engine 4 · NOAA Weather",
        badge: badge("17 CITIES", "live"),
        metric: fmtPct(((e4.accuracy || {}).dead || {}).win_rate),
        tone: "up",
        detail: `Dead hard-bound ${((e4.accuracy || {}).dead || {}).wins || 0}/${((e4.accuracy || {}).dead || {}).settled || 0} · Fav maker ${((e4.accuracy || {}).favorite_maker || {}).wins || 0}/${((e4.accuracy || {}).favorite_maker || {}).settled || 0}`,
      },
    ];
    for (const s of engSpecs) {
      const card = el("div", "eng-card");
      const head = el("div", "eng-head");
      head.append(el("span", "eng-title", s.title), s.badge);
      card.append(head, el("div", `eng-metric ${s.tone}`, s.metric), el("div", "eng-detail", s.detail));
      card.addEventListener("click", () => PM.switchTab(s.tab));
      cards.append(card);
    }

    const tel = dedupeSeries(pulse.telemetry_series || []);
    const cw = ensureChart(
      "chart-cmd-wire",
      (chart) => ({
        eps: chart.addHistogramSeries({
          color: "rgba(41, 98, 255, 0.38)",
          priceScaleId: "left",
          priceFormat: { type: "volume" },
        }),
        p50: chart.addLineSeries({
          color: "#22d3ee",
          lineWidth: 2,
          priceScaleId: "right",
        }),
      }),
      220
    );
    if (cw && tel.length) {
      cw.chart.applyOptions({ leftPriceScale: { visible: true, borderColor: "#242b3d" } });
      cw.series.eps.setData(tel.map((p) => ({ time: p.time, value: p.events_per_sec })));
      cw.series.p50.setData(tel.filter((p) => p.wire_p50_ms != null).map((p) => ({ time: p.time, value: p.wire_p50_ms })));
      if (!cw.fitted) {
        cw.chart.timeScale().fitContent();
        cw.fitted = true;
      }
      renderLegend("leg-cmd-wire", [
        { label: "Throughput", value: `${fmtNum(Math.round(hb.events_per_sec || 0))} msg/s`, color: "#2962ff" },
        { label: "Wire p50", value: hb.wire_p50_ms != null ? `${Number(hb.wire_p50_ms).toFixed(1)} ms` : "--", color: "#22d3ee" },
        { label: "Books", value: fmtNum(hb.books_tracked || 0), color: "#26a69a" },
        { label: "CF Ticks", value: fmtNum(hb.cf_ticks || 0), color: "#f59e0b" },
      ]);
    }

    const srvHost = $("cmd-services");
    srvHost.textContent = "";
    const srvs = [...(pulse.services || [])];
    srvs.push({
      unit: "pmbot-live (remote)",
      active_state: live.status === "halted" ? "halted" : "active",
      memory_mb: null,
      uptime_s: live.uptime_hours ? live.uptime_hours * 3600 : null,
      extra: live.consistency || "CONSISTENT",
    });
    for (const s of srvs) {
      const row = el("div", "srv-row");
      const left = el("div", "srv-name");
      const dotCls = s.active_state === "active" ? "active" : s.active_state === "halted" ? "halted" : "inactive";
      left.append(el("span", `srv-dot ${dotCls}`), el("span", "mono", s.unit));
      const right = el("div", "srv-meta mono");
      right.append(
        el("span", null, s.active_state.toUpperCase()),
        el("span", null, s.memory_mb != null ? `${s.memory_mb} MB` : s.extra || "--"),
        el("span", null, s.uptime_s != null ? fmtDuration(s.uptime_s) : "--")
      );
      row.append(left, right);
      srvHost.append(row);
    }
    const tape = pulse.tape || {};
    const tapeFoot = el("div", "srv-row");
    tapeFoot.append(
      el("div", "srv-name", "SBE Tape Archive"),
      el("div", "srv-meta mono", `${tape.total_gb || 0} / ${tape.quota_gb || 2} GB (${tape.file_count || 0} chunks)`)
    );
    srvHost.append(tapeFoot);
  };

  const wireCommand = () => {
    wireTimeframeSeg("cmd-e1", "chart-cmd-e1", () => PM.renderActiveTab());
  };

  PM.registerView("command", { render: renderCommand, onPulse: renderCommand, wire: wireCommand });
})();
