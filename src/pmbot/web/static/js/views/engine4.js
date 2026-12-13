(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtPct, fmtCents, toneCls, badge, makeKpi, buildTable } = PM;

  const renderEngine4 = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const e4 = snap.sbe.engine4_weather || {};
    const acc = e4.accuracy || {};

    const kpis = $("e4-kpis");
    kpis.textContent = "";
    const dead = acc.dead || {};
    const open = acc.open || {};
    const fav = acc.favorite_maker || {};
    kpis.append(
      makeKpi("Hard-Bound DEAD Accuracy", fmtPct(dead.win_rate), `${dead.wins || 0}/${dead.settled || 0} settled · ROI ${fmtPct(dead.roi_pct, true)}`, {
        badgeText: "GROUND TRUTH",
        badgeKind: "pass",
        tone: "up",
        accent: "var(--green)",
      }),
      makeKpi("Favorite-Maker Accuracy", fmtPct(fav.win_rate), `${fav.wins || 0}/${fav.settled || 0} settled · ROI ${fmtPct(fav.roi_pct, true)}`, {
        badgeText: "SHADOW SIM",
        badgeKind: "sim",
        tone: "up",
      }),
      makeKpi("Open-State Signals", fmtPct(open.win_rate), `${open.wins || 0}/${open.settled || 0} settled · ROI ${fmtPct(open.roi_pct, true)}`, {
        badgeText: "FORECAST",
        badgeKind: "est",
      }),
      makeKpi("Monitored Cities", `${(e4.cities || []).length}`, `Target date: ${e4.target_date || "--"} · 17/17 CLI audited`, {
        badgeText: "NWS / ASOS",
        badgeKind: "live",
        accent: "var(--cyan)",
      })
    );

    $("e4-date-sub").textContent = `Target date ${e4.target_date || "--"} · Observed METAR max °F vs remaining NWS forecast max °F`;
    const grid = $("e4-city-grid");
    grid.textContent = "";
    for (const c of e4.cities || []) {
      const card = el("div", "city-card");
      const top = el("div", "city-top");
      top.append(
        el("span", "city-icao", c.icao),
        badge(`MAX EDGE ${fmtPct(c.max_abs_edge * 100)}`, c.max_abs_edge >= 0.12 ? "est" : "muted")
      );
      const temps = el("div", "city-temps mono");
      temps.append(
        el("span", null, `Obs: ${c.observed_max_f != null ? `${c.observed_max_f.toFixed(1)}°F` : "--"}`),
        el("span", null, `Fcst: ${c.forecast_rem_max_f != null ? `${c.forecast_rem_max_f.toFixed(1)}°F` : "--"}`)
      );
      const states = el("div", "city-states");
      if (c.dead_tickers) states.append(badge(`${c.dead_tickers} DEAD`, "pass"));
      if (c.locked_tickers) states.append(badge(`${c.locked_tickers} LOCKED`, "live"));
      states.append(badge(`${c.open_tickers} OPEN`, "muted"));
      card.append(top, temps, states);
      grid.append(card);
    }

    const tbl = $("e4-signals-table");
    tbl.textContent = "";
    tbl.append(
      buildTable(
        [
          { label: "Station" },
          { label: "Ticker" },
          { label: "State" },
          { label: "Obs °F", num: true },
          { label: "Fcst °F", num: true },
          { label: "Fair", num: true },
          { label: "Bid/Ask", num: true },
          { label: "Edge", num: true },
          { label: "Rec" },
        ],
        (e4.signals || []).map((s) => [
          { text: s.icao, cls: "mono" },
          { text: s.ticker, cls: "mono" },
          badge(s.hard_state.toUpperCase(), s.hard_state === "dead" ? "pass" : s.hard_state === "locked" ? "live" : "muted"),
          s.observed_max_f != null ? s.observed_max_f.toFixed(1) : "--",
          s.forecast_rem_max_f != null ? s.forecast_rem_max_f.toFixed(1) : "--",
          fmtCents(s.fair_prob),
          `${fmtCents(s.market_bid)}/${fmtCents(s.market_ask)}`,
          { text: fmtPct(s.edge * 100, true), cls: toneCls(s.edge) },
          s.recommended_side ? badge(`${s.recommended_side.toUpperCase()} @ ${fmtCents(s.recommended_price)}`, "sim") : "--",
        ]),
        "No weather signals for target date."
      )
    );
  };

  PM.registerView("engine4", { render: renderEngine4 });
})();
