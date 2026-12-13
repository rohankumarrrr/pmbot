(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtUsd, fmtPct, fmtCents, fmtNum, fmtTs, badge, ensureChart, makeKpi, buildTable, renderHBarList } = PM;

  const renderEngine2 = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const e2 = snap.sbe.engine2_rfq || {};

    const kpis = $("e2-kpis");
    kpis.textContent = "";
    kpis.append(
      makeKpi("Deduplicated RFQs", fmtNum(e2.dedup_evaluated), "Unique independent cross-category combos", {
        badgeText: "SHADOW SIM",
        badgeKind: "sim",
        accent: "var(--violet)",
      }),
      makeKpi("Quoteable RFQs", fmtNum(e2.dedup_quoted), `${fmtPct(e2.quoteable_pct)} pass dual-bid & fee hurdles`, {
        badgeText: "QUOTEABLE",
        badgeKind: "pass",
        tone: "up",
        accent: "var(--good)",
      }),
      makeKpi("Session Wire Volume", fmtNum(e2.session_seen), `Indep: ${fmtNum(e2.session_independent)} · Quoted: ${fmtNum(e2.session_quoted)}`, {
        badgeText: "LIVE SBE",
        badgeKind: "live",
        accent: "var(--info)",
      }),
      makeKpi("Average Parlay Legs", `${e2.avg_legs || 0}`, "Exact Poisson-binomial DP pricing", {
        badgeText: "MULTI-LEG",
        badgeKind: "muted",
      })
    );

    const funnel = $("e2-funnel");
    funnel.textContent = "";
    const stages = [
      { label: "1. Raw SBE RFQs Seen (latest session)", val: e2.session_seen || 0, pct: 100, cls: "blue" },
      {
        label: "2. Independent Cross-Category Combos",
        val: e2.session_independent || 0,
        pct: e2.session_seen ? (100 * e2.session_independent) / e2.session_seen : 0,
        cls: "accruing",
      },
      {
        label: "3. Quoteable After Margin & Fee Model",
        val: e2.session_quoted || 0,
        pct: e2.session_seen ? (100 * e2.session_quoted) / e2.session_seen : 0,
        cls: "payable",
      },
    ];
    for (const st of stages) {
      const row = el("div", "funnel-row");
      const hd = el("div", "funnel-head");
      hd.append(el("span", null, st.label), el("span", "mono", `${fmtNum(st.val)} (${st.pct.toFixed(1)}%)`));
      const track = el("div", "bar-track");
      const fill = el("div", `bar-fill ${st.cls}`);
      fill.style.width = `${Math.max(2, Math.min(100, st.pct))}%`;
      track.append(fill);
      row.append(hd, track);
      funnel.append(row);
    }
    $("e2-readiness").textContent = e2.readiness_stage || "";

    const spreadData = e2.spread_histogram || [];
    const ch = ensureChart(
      "chart-e2-spread",
      (chart) => ({
        hist: chart.addHistogramSeries({ color: "#2962ff" }),
      }),
      260
    );
    if (ch && spreadData.length) {
      ch.chart.applyOptions({
        timeScale: {
          timeVisible: false,
          tickMarkFormatter: (t) => `${t}c`,
        },
      });
      const bucketed = new Map();
      for (const d of spreadData) {
        const c = Math.max(1, Math.round(Number(d.spread_cents)));
        bucketed.set(c, (bucketed.get(c) || 0) + Number(d.count || 0));
      }
      const histPoints = Array.from(bucketed.entries())
        .sort((a, b) => a[0] - b[0])
        .map(([cents, count]) => ({
          time: cents,
          value: count,
          color: cents >= 4 ? "#089981" : "#2962ff",
        }));
      ch.series.hist.setData(histPoints);
      ch.chart.timeScale().fitContent();
    }

    renderHBarList(
      $("e2-legs-bars"),
      (e2.by_leg_count || []).map((l) => ({
        label: `${l.legs} legs`,
        value: l.quoted,
        display: `${fmtNum(l.quoted)} / ${fmtNum(l.evaluated)}`,
      })),
      "payable"
    );

    renderHBarList(
      $("e2-reject-bars"),
      (e2.reject_reasons || []).map((r) => {
        let lbl = String(r.reason || "");
        try {
          const parsed = JSON.parse(lbl);
          if (Array.isArray(parsed)) lbl = parsed.join(", ");
        } catch (_err) {
          lbl = lbl.replace(/^\[|\]$/g, "").replace(/"/g, "");
        }
        return { label: lbl, value: r.count };
      }),
      "red"
    );

    const tbl = $("e2-recent-table");
    tbl.textContent = "";
    tbl.append(
      buildTable(
        [
          { label: "Time" },
          { label: "Status" },
          { label: "Legs", num: true },
          { label: "Target $", num: true },
          { label: "Fair p", num: true },
          { label: "YES Bid", num: true },
          { label: "NO Bid", num: true },
          { label: "Spread", num: true },
          { label: "Collection" },
        ],
        (e2.recent || []).map((r) => [
          { text: fmtTs(r.ts), cls: "mono" },
          r.should_quote ? badge("QUOTE", "pass") : badge("SKIP", "muted"),
          r.leg_count,
          r.target_cost != null ? fmtUsd(r.target_cost, 0) : "--",
          fmtCents(r.p_mid),
          r.yes_bid > 0 ? fmtCents(r.yes_bid) : "--",
          r.no_bid > 0 ? fmtCents(r.no_bid) : "--",
          r.spread != null ? fmtCents(r.spread) : "--",
          { text: r.collection, cls: "mono" },
        ]),
        "No RFQ signals stored yet."
      )
    );
  };

  PM.registerView("engine2", { render: renderEngine2 });
})();
