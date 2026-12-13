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

  const syncSeg = (containerId, attr, value) => {
    const box = $(containerId);
    if (!box) return;
    for (const btn of box.querySelectorAll(".seg-btn")) {
      btn.classList.toggle("active", btn.dataset[attr] === value);
    }
  };

  const wireTimeframeSeg = (groupName, chartId, onChange) => {
    const group = document.querySelector(`[data-tf-group="${groupName}"]`);
    if (!group) return;
    for (const btn of group.querySelectorAll(".seg-btn")) {
      btn.addEventListener("click", () => {
        state.tf[groupName] = btn.dataset.tf;
        for (const b of group.querySelectorAll(".seg-btn")) b.classList.toggle("active", b === btn);
        if (state.charts[chartId]) state.charts[chartId].fitted = false;
        onChange();
      });
    }
  };

  const views = new Map();

  const registerView = (name, view) => {
    views.set(name, view);
  };

  window.PM = {
    state,
    $,
    el,
    fmtUsd,
    fmtSignedUsd,
    fmtPct,
    fmtCents,
    fmtPrice,
    fmtNum,
    fmtDuration,
    fmtTs,
    fmtClock,
    toneCls,
    badge,
    dedupeSeries,
    filterByTimeframe,
    chartOptions,
    ensureChart,
    renderLegend,
    makeKpi,
    buildTable,
    renderHBarList,
    syncSeg,
    wireTimeframeSeg,
    views,
    registerView,
  };
})();
