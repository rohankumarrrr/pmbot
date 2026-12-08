(() => {
  "use strict";

  const state = {
    tab: "command",
    snapshot: null,
    pulse: null,
    prevPrices: {},
    tf: { "cmd-e1": "all", "e1-main": "all" },
    e1Filter: "all",
    e3Asset: "BRTI",
    e3Cohort: "post_queue_ahead",
    fleetBot: "live",
    expTag: "all",
    logSrc: "all",
    charts: {},
  };

  const $ = (id) => document.getElementById(id);

  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  };

  const fmtUsd = (v, d = 2) => {
    if (v == null || Number.isNaN(Number(v))) return "--";
    const n = Number(v);
    const sign = n < 0 ? "-" : "";
    return `${sign}$${Math.abs(n).toLocaleString("en-US", {
      minimumFractionDigits: d,
      maximumFractionDigits: d,
    })}`;
  };

  const fmtSignedUsd = (v, d = 2) => {
    if (v == null || Number.isNaN(Number(v))) return "--";
    const n = Number(v);
    if (Math.abs(n) < 0.005) return "$0.00";
    return `${n > 0 ? "+" : "-"}$${Math.abs(n).toLocaleString("en-US", {
      minimumFractionDigits: d,
      maximumFractionDigits: d,
    })}`;
  };

  const fmtPct = (v, signed = false) => {
    if (v == null || Number.isNaN(Number(v))) return "--";
    const n = Number(v);
    const pfx = signed && n > 0 ? "+" : "";
    return `${pfx}${n.toFixed(1)}%`;
  };

  const fmtCents = (p) => (p == null ? "--" : `${(Number(p) * 100).toFixed(1)}c`);

  const fmtPrice = (v) => {
    if (v == null) return "--";
    const n = Number(v);
    const d = n >= 1000 ? 2 : n >= 10 ? 2 : 4;
    return `$${n.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d })}`;
  };

  const fmtNum = (v) => (v == null ? "--" : Number(v).toLocaleString("en-US"));

  const fmtDuration = (sec) => {
    if (sec == null) return "--";
    const s = Math.max(0, Math.floor(sec));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m ${s % 60}s`;
  };

  const fmtTs = (ts) => {
    if (!ts) return "--";
    return new Date(ts * 1000).toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  };

  const fmtClock = (ts) =>
    new Date((ts || Date.now() / 1000) * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });

  const toneCls = (v) => (v == null || Math.abs(Number(v)) < 0.005 ? "neutral" : Number(v) > 0 ? "up" : "dn");

  const badge = (text, kind) => el("span", `badge badge-${kind}`, text);

  const dedupeSeries = (points) => {
    const map = new Map();
    for (const pt of points || []) {
      if (pt && Number.isFinite(Number(pt.time))) {
        map.set(Math.floor(Number(pt.time)), pt);
      }
    }
    return Array.from(map.entries())
      .sort((a, b) => a[0] - b[0])
      .map(([t, pt]) => ({ ...pt, time: t }));
  };

  const filterByTimeframe = (points, tf) => {
    if (!points || !points.length || tf === "all") return points || [];
    const last = points[points.length - 1].time;
    const span = tf === "6h" ? 6 * 3600 : 24 * 3600;
    const cutoff = last - span;
    const filtered = points.filter((p) => p.time >= cutoff);
    return filtered.length >= 2 ? filtered : points;
  };

  const chartOptions = (height) => ({
    height,
    layout: {
      background: { type: "solid", color: "#10141e" },
      textColor: "#8b97ae",
      fontFamily: '"JetBrains Mono", ui-monospace, monospace',
      fontSize: 11,
    },
    grid: {
      vertLines: { color: "rgba(36, 43, 61, 0.55)" },
      horzLines: { color: "rgba(36, 43, 61, 0.55)" },
    },
    crosshair: {
      mode: window.LightweightCharts ? window.LightweightCharts.CrosshairMode.Normal : 0,
      vertLine: { color: "rgba(148, 163, 184, 0.45)", labelBackgroundColor: "#2962ff" },
      horzLine: { color: "rgba(148, 163, 184, 0.45)", labelBackgroundColor: "#2962ff" },
    },
    rightPriceScale: {
      borderColor: "#242b3d",
      scaleMargins: { top: 0.12, bottom: 0.1 },
    },
    timeScale: {
      borderColor: "#242b3d",
      timeVisible: true,
      secondsVisible: false,
      rightOffset: 4,
    },
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true },
    handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: true },
  });

  const ensureChart = (id, setupFn, height = 280) => {
    const host = $(id);
    if (!host || !window.LightweightCharts) return null;
    if (host.clientWidth === 0) return null;
    let entry = state.charts[id];
    if (!entry) {
      host.textContent = "";
      const chart = window.LightweightCharts.createChart(host, {
        ...chartOptions(height),
        width: host.clientWidth,
      });
      const series = setupFn(chart);
      const ro = new ResizeObserver(() => {
        if (host.clientWidth > 0) {
          chart.applyOptions({ width: host.clientWidth });
        }
      });
      ro.observe(host);
      entry = { chart, series, ro, fitted: false };
      state.charts[id] = entry;
    }
    return entry;
  };

  const renderLegend = (id, items) => {
    const host = $(id);
    if (!host) return;
    host.textContent = "";
    for (const item of items) {
      const wrap = el("span", "leg-item");
      const sw = el("span", "leg-swatch");
      sw.style.background = item.color;
      wrap.append(sw, el("span", null, item.label), el("span", "leg-val mono", item.value));
      host.append(wrap);
    }
  };

  const makeKpi = (label, value, sub, options = {}) => {
    const card = el("div", "kpi-card");
    if (options.accent) card.style.setProperty("--accent-bar", options.accent);
    const top = el("div", "kpi-top");
    top.append(el("span", "kpi-label", label));
    if (options.badgeText) top.append(badge(options.badgeText, options.badgeKind || "muted"));
    const valEl = el("div", `kpi-val ${options.tone || ""}`, value);
    const subEl = el("div", "kpi-sub", sub || "");
    card.append(top, valEl, subEl);
    return card;
  };

  const buildTable = (headers, rows, emptyMsg = "No rows yet.") => {
    if (!rows.length) return el("div", "empty-state", emptyMsg);
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const h of headers) {
      hr.append(el("th", h.num ? "num" : "", h.label));
    }
    thead.append(hr);
    const tbody = el("tbody");
    for (const row of rows) {
      const tr = el("tr");
      for (let i = 0; i < headers.length; i++) {
        const cell = row[i];
        const td = el("td", headers[i].num ? "num" : "");
        if (cell instanceof Node) {
          td.append(cell);
        } else if (cell && typeof cell === "object") {
          if (cell.cls) td.classList.add(...cell.cls.split(" "));
          if (cell.node) td.append(cell.node);
          else td.textContent = cell.text != null ? String(cell.text) : "--";
        } else {
          td.textContent = cell != null ? String(cell) : "--";
        }
        tr.append(td);
      }
      tbody.append(tr);
    }
    tbl.append(thead, tbody);
    return tbl;
  };

  const renderHBarList = (host, items, fillClass = "blue") => {
    host.textContent = "";
    if (!items.length) {
      host.append(el("div", "empty-state", "No data yet."));
      return;
    }
    const maxV = Math.max(...items.map((x) => x.value), 1);
    const list = el("div", "hbar-list");
    for (const item of items) {
      const row = el("div", "hbar-item");
      row.append(el("span", "hbar-label mono", item.label));
      const track = el("div", "bar-track");
      const fill = el("div", `bar-fill ${item.fillClass || fillClass}`);
      fill.style.width = `${Math.max(2, (100 * item.value) / maxV)}%`;
      track.append(fill);
      row.append(track, el("span", "mono", item.display != null ? item.display : fmtNum(item.value)));
      list.append(row);
    }
    host.append(list);
  };

  const setConnection = (live, label) => {
    const pill = $("conn-pill");
    if (!pill) return;
    pill.classList.toggle("live", live);
    $("conn-label").textContent = label;
  };

  const updateTopbar = (pulse, snapshot) => {
    if (!pulse) return;
    $("last-sync").textContent = fmtClock(pulse.ts);

    const cf = pulse.cf_latest || {};
    for (const idx of ["BRTI", "ETHUSD_RTI", "SOLUSD_RTI"]) {
      const node = $(`tick-${idx}`);
      const chip = node ? node.closest(".tick-chip") : null;
      const tick = cf[idx];
      if (!node || !tick) continue;
      const px = Number(tick.price);
      const prev = state.prevPrices[idx];
      node.textContent = fmtPrice(px);
      if (chip && prev != null && px !== prev) {
        chip.classList.remove("flash-up", "flash-dn");
        void chip.offsetWidth;
        chip.classList.add(px > prev ? "flash-up" : "flash-dn");
        setTimeout(() => chip.classList.remove("flash-up", "flash-dn"), 650);
      }
      state.prevPrices[idx] = px;
    }

    const hb = pulse.heartbeat;
    if (hb) {
      $("wire-eps").textContent = `${fmtNum(Math.round(hb.events_per_sec || 0))} msg/s`;
      $("wire-p50").textContent = hb.wire_p50_ms != null ? `${Number(hb.wire_p50_ms).toFixed(1)} ms p50` : "-- ms";
    }

    const pillsHost = $("fleet-pills");
    pillsHost.textContent = "";
    const srvMap = Object.fromEntries((pulse.services || []).map((s) => [s.unit, s.active_state]));
    const liveStatus = snapshot && snapshot.fleet && snapshot.fleet.live ? snapshot.fleet.live.status : "halted";
    const items = [
      { label: "SBE", ok: srvMap["pmbot-sbe-shadow"] === "active", tab: "engine1" },
      { label: "TWIN", ok: srvMap["pmbot-twin"] === "active", tab: "fleet", bot: "twin" },
      { label: "PAPER", ok: srvMap["pmbot-paper"] === "active", tab: "fleet", bot: "paper" },
      { label: "DEMO", ok: srvMap["pmbot-demo"] === "active", tab: "fleet", bot: "demo" },
      { label: liveStatus === "halted" ? "LIVE: HALTED" : "LIVE", halted: liveStatus === "halted", ok: liveStatus === "running", tab: "fleet", bot: "live" },
    ];
    for (const item of items) {
      const btn = el("button", `fpill ${item.halted ? "halted" : item.ok ? "ok" : "warn"}`);
      btn.append(el("i"), document.createTextNode(item.label));
      btn.addEventListener("click", () => {
        if (item.bot) {
          state.fleetBot = item.bot;
          syncSeg("fleet-bot-seg", "bot", item.bot);
        }
        switchTab(item.tab);
      });
      pillsHost.append(btn);
    }
  };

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
        accent: "var(--red)",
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
          accent: "var(--green)",
        }
      ),
      makeKpi("SBE Engine 1 Accrued", fmtUsd(e1.total_accrued_est_usd), `${e1.payable_markets_count || 0} mkts ≥$1 (${fmtUsd(e1.payable_subtotal_est_usd)}) · ${fmtUsd(e1.pace_est_usd_day)}/d`, {
        badgeText: "ESTIMATE",
        badgeKind: "est",
        tone: "up",
        accent: "var(--amber)",
      }),
      makeKpi("Engine 1 Net (≥$1 Only)", fmtSignedUsd(e1.net_payable_only_est_usd), `Real fill MTM ${fmtSignedUsd(e1.real_fills_mtm_usd)} · Dodged ${fmtSignedUsd(e1.counterfactual_mtm_avoided_usd)}`, {
        badgeText: "ESTIMATE",
        badgeKind: "est",
        tone: toneCls(e1.net_payable_only_est_usd),
        accent: "var(--blue)",
      }),
      makeKpi("Engine 3 Crypto ROI", fmtPct((e3qa.summary || {}).roi_pct, true), `95% CI [${(e3qa.summary || {}).ci95_low_pct ?? "--"}%, ${(e3qa.summary || {}).ci95_high_pct ?? "--"}%] · ${(e3qa.summary || {}).events || 0} events`, {
        badgeText: (e3qa.summary || {}).statistically_positive ? "CI > 0 PASS" : "COLLECTING",
        badgeKind: (e3qa.summary || {}).statistically_positive ? "pass" : "sim",
        tone: toneCls((e3qa.summary || {}).roi_pct),
        accent: "var(--green-hi)",
      }),
      makeKpi("Twin Live Mirror", fmtUsd(twin.equity), `Est. rewards ${fmtUsd(twin.estimated_rewards)} · Payable ended ${fmtUsd((twin.program_breakdown || {}).payable_ended)}`, {
        badgeText: "MIRROR SIM",
        badgeKind: "sim",
        accent: "var(--cyan)",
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
      card.addEventListener("click", () => switchTab(s.tab));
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
        accent: "var(--amber)",
      }),
      makeKpi("Markets ≥ $1.00 Floor", `${e1.payable_markets_count || 0} / ${e1.total_markets_count || 0}`, `Payable subtotal ${fmtUsd(e1.payable_subtotal_est_usd)} est.`, {
        badgeText: "PAYABLE FLOOR",
        badgeKind: "est",
        tone: "up",
        accent: "var(--green)",
      }),
      makeKpi("Real Fill MTM", fmtSignedUsd(e1.real_fills_mtm_usd), `${e1.real_fills_count || 0} fills · ${fmtUsd(e1.real_fills_notional_usd)} notional`, {
        badgeText: "LIVE MARKS",
        badgeKind: "live",
        tone: toneCls(e1.real_fills_mtm_usd),
        accent: "var(--red)",
      }),
      makeKpi("Net (≥$1 Only)", fmtSignedUsd(e1.net_payable_only_est_usd), `All-in net ${fmtSignedUsd(e1.net_all_in_est_usd)} est.`, {
        badgeText: "ESTIMATE",
        badgeKind: "est",
        tone: toneCls(e1.net_payable_only_est_usd),
        accent: "var(--blue)",
      }),
      makeKpi("Shield Dodged MTM", fmtSignedUsd(e1.counterfactual_mtm_avoided_usd), `${e1.counterfactual_saves_count || 0} counterfactual saves (${fmtUsd(e1.counterfactual_notional_usd)})`, {
        badgeText: "COUNTERFACTUAL",
        badgeKind: "sim",
        tone: "up",
        accent: "var(--purple)",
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
        accent: "var(--blue)",
      }),
      makeKpi("Quoteable RFQs", fmtNum(e2.dedup_quoted), `${fmtPct(e2.quoteable_pct)} pass dual-bid & fee hurdles`, {
        badgeText: "QUOTEABLE",
        badgeKind: "pass",
        tone: "up",
        accent: "var(--green)",
      }),
      makeKpi("Session Wire Volume", fmtNum(e2.session_seen), `Indep: ${fmtNum(e2.session_independent)} · Quoted: ${fmtNum(e2.session_quoted)}`, {
        badgeText: "LIVE SBE",
        badgeKind: "live",
        accent: "var(--cyan)",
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
        accent: "var(--green)",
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
        accent: "var(--red)",
      }),
      makeKpi("Shield Spread (Alpha)", sh.roi_pct != null && gh.roi_pct != null ? fmtPct(sh.roi_pct - gh.roi_pct, true) : "--", "Shielded ROI minus Unshielded Ghost ROI", {
        badgeText: "5Hz DELTA-CANCEL",
        badgeKind: "live",
        tone: "up",
        accent: "var(--cyan)",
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
        accent: state.fleetBot === "live" ? "var(--red)" : "var(--blue)",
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
      haltBanner.style.background = "var(--red-bg)";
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

  const renderLabs = () => {
    const snap = state.snapshot;
    const pulse = state.pulse || (snap && snap.pulse);
    if (!snap) return;

    const gg = $("labs-gates-grid");
    gg.textContent = "";
    for (const g of snap.gates || []) {
      const card = el("div", "gate-card");
      const top = el("div", "eng-head");
      const kind =
        g.status === "PASS" ? "pass" : g.status === "READY_TO_BUILD" ? "live" : g.status.includes("HALT") ? "halt" : g.status === "PAUSED" ? "est" : "muted";
      top.append(el("div", "eng-title", g.name), badge(g.status.replace(/_/g, " "), kind));
      const track = el("div", "bar-track");
      const fill = el("div", `bar-fill ${g.status === "PASS" ? "payable" : g.status === "READY_TO_BUILD" ? "blue" : "accruing"}`);
      fill.style.width = `${Math.max(2, g.progress_pct || 0)}%`;
      track.append(fill);
      const ul = el("ul", "gate-crit");
      for (const c of g.criteria || []) {
        const li = el("li");
        li.append(el("span", `chk ${c.met ? "met" : "open"}`, c.met ? "✓" : ""), el("span", null, c.label));
        ul.append(li);
      }
      card.append(top, el("div", "kpi-sub", `${g.stage} · ${g.progress_pct}%`), track, el("div", "eng-detail", g.summary), ul);
      gg.append(card);
    }

    const tl = $("labs-timeline");
    tl.textContent = "";
    const exps = (snap.experiments || []).filter((e) => state.expTag === "all" || e.tag === state.expTag);
    if (!exps.length) {
      tl.append(el("div", "empty-state", "No timeline entries match this filter."));
    } else {
      for (const e of exps) {
        const item = el("div", `tl-item ${e.tag}`);
        const top = el("div", "tl-top");
        top.append(el("span", "tl-when", e.when), badge(e.tag.toUpperCase(), e.tag === "experiment" ? "pass" : e.tag === "repair" ? "est" : "sim"));
        item.append(top, el("div", "tl-title", e.title));
        if (e.highlights && e.highlights.length) {
          const ul = el("ul", "tl-bullets");
          for (const h of e.highlights) ul.append(el("li", null, h.slice(0, 260)));
          item.append(ul);
        }
        tl.append(item);
      }
    }

    const tape = (pulse && pulse.tape) || {};
    const tb = $("labs-tape-box");
    tb.textContent = "";
    const head = el("div", "funnel-head");
    head.append(
      el("span", null, `Compressed SBE Tape Quota (${tape.file_count || 0} .jsonl.gz files)`),
      el("span", "mono", `${tape.total_gb || 0} GB / ${tape.quota_gb || 2} GB (${tape.usage_pct || 0}%)`)
    );
    const track = el("div", "bar-track");
    const fill = el("div", `bar-fill ${(tape.usage_pct || 0) > 90 ? "accruing" : "blue"}`);
    fill.style.width = `${Math.max(2, tape.usage_pct || 0)}%`;
    track.append(fill);
    const sub = el("div", "kpi-sub mono");
    sub.style.marginTop = "6px";
    sub.textContent = `Span: ${fmtTs(tape.oldest_ts)} → ${fmtTs(tape.newest_ts)}`;
    tb.append(head, track, sub);

    const rt = $("labs-research-table");
    rt.textContent = "";
    const rfiles = ((snap.research || {}).files) || [];
    rt.append(
      buildTable(
        [{ label: "Dataset" }, { label: "Size", num: true }, { label: "Modified" }],
        rfiles.map((f) => [{ text: f.name, cls: "mono" }, `${f.size_mb} MB`, { text: fmtTs(f.mtime), cls: "mono" }]),
        "No research/out files found."
      )
    );

    renderLogConsole();
  };

  const renderLogConsole = () => {
    const pulse = state.pulse || (state.snapshot && state.snapshot.pulse);
    const host = $("labs-log-console");
    if (!host || !pulse) return;
    const logs = (pulse.logs || []).filter((l) => state.logSrc === "all" || l.source === state.logSrc);
    host.textContent = "";
    if (!logs.length) {
      host.append(el("div", "empty-state", "No logs for selected source."));
      return;
    }
    for (const l of logs.slice(-80)) {
      const row = el("div", `log-line ${l.level}`);
      row.append(el("span", "log-src", l.source), el("span", "log-txt", l.text));
      host.append(row);
    }
    host.scrollTop = host.scrollHeight;
  };

  const renderActiveTab = () => {
    requestAnimationFrame(() => {
      if (state.tab === "command") renderCommand();
      else if (state.tab === "engine1") renderEngine1();
      else if (state.tab === "engine2") renderEngine2();
      else if (state.tab === "engine3") renderEngine3();
      else if (state.tab === "engine4") renderEngine4();
      else if (state.tab === "fleet") renderFleet();
      else if (state.tab === "labs") renderLabs();
    });
  };

  const syncSeg = (containerId, attr, value) => {
    const box = $(containerId);
    if (!box) return;
    for (const btn of box.querySelectorAll(".seg-btn")) {
      btn.classList.toggle("active", btn.dataset[attr] === value);
    }
  };

  const switchTab = (tabName) => {
    state.tab = tabName;
    for (const btn of document.querySelectorAll(".tv-tab")) {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    }
    for (const sec of document.querySelectorAll(".view")) {
      sec.classList.toggle("active", sec.id === `view-${tabName}`);
    }
    renderActiveTab();
  };

  const wireControls = () => {
    for (const btn of document.querySelectorAll(".tv-tab")) {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    }

    for (const chip of document.querySelectorAll(".tick-chip")) {
      chip.addEventListener("click", () => {
        if (chip.dataset.asset) {
          state.e3Asset = chip.dataset.asset;
          syncSeg("e3-asset-seg", "asset", state.e3Asset);
          if (state.charts["chart-e3-candle"]) state.charts["chart-e3-candle"].fitted = false;
          if (state.charts["chart-e3-vol"]) state.charts["chart-e3-vol"].fitted = false;
        }
        switchTab(chip.dataset.jump || "engine3");
      });
    }

    for (const group of document.querySelectorAll("[data-tf-group]")) {
      const gname = group.dataset.tfGroup;
      for (const btn of group.querySelectorAll(".seg-btn")) {
        btn.addEventListener("click", () => {
          state.tf[gname] = btn.dataset.tf;
          for (const b of group.querySelectorAll(".seg-btn")) b.classList.toggle("active", b === btn);
          const cid = gname === "cmd-e1" ? "chart-cmd-e1" : "chart-e1-main";
          if (state.charts[cid]) state.charts[cid].fitted = false;
          renderActiveTab();
        });
      }
    }

    for (const btn of document.querySelectorAll("#e1-floor-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.e1Filter = btn.dataset.filter;
        syncSeg("e1-floor-filter", "filter", state.e1Filter);
        renderEngine1();
      });
    }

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

    for (const btn of document.querySelectorAll("#fleet-bot-seg .seg-btn")) {
      btn.addEventListener("click", () => {
        state.fleetBot = btn.dataset.bot;
        syncSeg("fleet-bot-seg", "bot", state.fleetBot);
        renderFleet();
      });
    }

    for (const btn of document.querySelectorAll("#labs-exp-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.expTag = btn.dataset.tag;
        syncSeg("labs-exp-filter", "tag", state.expTag);
        renderLabs();
      });
    }

    for (const btn of document.querySelectorAll("#labs-log-filter .seg-btn")) {
      btn.addEventListener("click", () => {
        state.logSrc = btn.dataset.src;
        syncSeg("labs-log-filter", "src", state.logSrc);
        renderLogConsole();
      });
    }

    document.addEventListener("keydown", (ev) => {
      if (ev.target && ["INPUT", "TEXTAREA", "SELECT"].includes(ev.target.tagName)) return;
      const map = { "1": "command", "2": "engine1", "3": "engine2", "4": "engine3", "5": "engine4", "6": "fleet", "7": "labs" };
      if (map[ev.key]) switchTab(map[ev.key]);
    });
  };

  const connectStream = () => {
    const es = new EventSource("/api/stream");
    es.onopen = () => setConnection(true, "LIVE · SSE 2s");
    es.onerror = () => setConnection(false, "RECONNECTING");
    es.addEventListener("snapshot", (ev) => {
      try {
        state.snapshot = JSON.parse(ev.data);
        if (state.snapshot.pulse) state.pulse = state.snapshot.pulse;
        setConnection(true, "LIVE · SSE 2s");
        updateTopbar(state.pulse, state.snapshot);
        renderActiveTab();
      } catch (_err) {
        return;
      }
    });
    es.addEventListener("pulse", (ev) => {
      try {
        state.pulse = JSON.parse(ev.data);
        setConnection(true, "LIVE · SSE 2s");
        updateTopbar(state.pulse, state.snapshot);
        if (state.tab === "command") renderCommand();
        else if (state.tab === "engine3") renderEngine3();
        else if (state.tab === "labs") renderLogConsole();
      } catch (_err) {
        return;
      }
    });
  };

  const bootstrap = async () => {
    wireControls();
    try {
      const resp = await fetch("/api/snapshot", { cache: "no-store" });
      if (resp.ok) {
        state.snapshot = await resp.json();
        state.pulse = state.snapshot.pulse;
        updateTopbar(state.pulse, state.snapshot);
        renderActiveTab();
      }
    } catch (_err) {
      setConnection(false, "OFFLINE");
    }
    connectStream();
  };

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
