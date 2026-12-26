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
    fleetBot: "sbe_live",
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

  const cssToken = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

  const palette = Object.freeze({
    estimate: cssToken("--lilac"),
    good: cssToken("--good"),
    bad: cssToken("--error"),
    sky: cssToken("--sky"),
    teal: cssToken("--teal"),
    orchid: cssToken("--orchid"),
    rosewood: cssToken("--rosewood"),
    indigo: cssToken("--indigo"),
    muted: cssToken("--dim"),
  });

  const chartTheme = Object.freeze({
    text: cssToken("--dim"),
    grid: cssToken("--grid-line"),
    crosshair: cssToken("--crosshair"),
    crosshairLabel: cssToken("--control-hover"),
    font: cssToken("--font-ui"),
  });

  const withAlpha = (color, alpha) => {
    const hex = /^#([0-9a-f]{6})$/i.exec(String(color || "").trim());
    if (!hex) return color;
    const n = parseInt(hex[1], 16);
    return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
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

  const wholePct = (v) => {
    if (v == null || Number.isNaN(Number(v))) return "--";
    const n = Number(v);
    return Number.isInteger(n) ? `${n}%` : fmtPct(n);
  };

  const fmtCents = (p) => {
    if (p == null || Number.isNaN(Number(p))) return "--";
    const cents = Number(p) * 100;
    const whole = Math.round(cents);
    return Math.abs(cents - whole) < 0.05 ? `${whole}¢` : `${cents.toFixed(1)}¢`;
  };

  const trimDecimal = (n) => (Number.isInteger(n) ? String(n) : n.toFixed(1));

  const fmtBidAsk = (bid, ask) =>
    bid == null || ask == null ? "--" : `${trimDecimal(Math.round(Number(bid) * 1000) / 10)}–${fmtCents(ask)}`;

  const fmtOdds = (p) => (p == null ? "--" : `${trimDecimal(Math.round(Number(p) * 1000) / 10)}%`);

  const fmtMispricing = (edge) => {
    if (edge == null) return "--";
    const cents = Math.abs(Number(edge)) * 100;
    if (cents < 0.05) return "None";
    return `${trimDecimal(Math.round(cents * 10) / 10)}¢ too ${Number(edge) < 0 ? "high" : "low"}`;
  };

  const fmtPrice = (v) => {
    if (v == null) return "--";
    const n = Number(v);
    const d = n >= 10 ? 2 : 4;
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

  const FEED_STOPPED_AFTER_S = 180;

  const feedStoppedFor = (ts, pulse) => (pulse.ts - ts > FEED_STOPPED_AFTER_S ? fmtDuration(pulse.ts - ts) : null);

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
      hour: "numeric",
      minute: "2-digit",
      second: "2-digit",
    });

  const toneCls = (v) => (v == null || Math.abs(Number(v)) < 0.005 ? "neutral" : Number(v) > 0 ? "up" : "dn");

  const badge = (text, kind = "neutral") => el("span", `badge badge-${kind}`, text);

  const statusChip = (word, dotCls = "dot-dim") => {
    const chip = el("span", "status-chip");
    chip.append(el("i", `dot ${dotCls}`), el("span", null, word));
    return chip;
  };

  const explain = (text, label) => {
    const dot = el("button", "explain-dot", "?");
    dot.type = "button";
    dot.dataset.explain = text;
    dot.setAttribute("aria-label", label ? `${label}: ${text}` : text);
    return dot;
  };

  const term = (label, text) => {
    const wrap = el("span", "term");
    wrap.append(el("span", "term-label", label), explain(text, label));
    return wrap;
  };

  const emptyState = (text) => el("div", "empty-state", text);

  const keepScroll = (host, build) => {
    const left = host.scrollLeft;
    const top = host.scrollTop;
    host.textContent = "";
    host.append(build());
    host.scrollLeft = left;
    host.scrollTop = top;
  };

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

  const LINE_SOLID = 0;
  const LINE_DOTTED = 1;
  const LINE_DASHED = 2;
  const LINE_TYPE_SIMPLE = 0;

  const chartOptions = (height) => ({
    height,
    layout: {
      background: { type: "solid", color: "transparent" },
      textColor: chartTheme.text,
      fontFamily: chartTheme.font,
      fontSize: 11,
      attributionLogo: false,
    },
    grid: {
      vertLines: { visible: false },
      horzLines: { color: chartTheme.grid },
    },
    crosshair: {
      mode: window.LightweightCharts ? window.LightweightCharts.CrosshairMode.Normal : 0,
      vertLine: { color: chartTheme.crosshair, width: 1, style: LINE_DASHED, labelBackgroundColor: chartTheme.crosshairLabel },
      horzLine: { color: chartTheme.crosshair, width: 1, style: LINE_DASHED, labelBackgroundColor: chartTheme.crosshairLabel },
    },
    rightPriceScale: {
      borderVisible: false,
      scaleMargins: { top: 0.14, bottom: 0.12 },
    },
    leftPriceScale: {
      borderVisible: false,
      scaleMargins: { top: 0.14, bottom: 0.12 },
    },
    timeScale: {
      borderVisible: false,
      timeVisible: true,
      secondsVisible: false,
      rightOffset: 4,
    },
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true },
    handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: true },
  });

  const seriesBase = (color) => ({
    lineWidth: 2,
    lineType: LINE_TYPE_SIMPLE,
    crosshairMarkerRadius: 3,
    lastValueVisible: true,
    priceLineVisible: true,
    priceLineStyle: LINE_DOTTED,
    priceLineWidth: 1,
    priceLineColor: withAlpha(color, 0.35),
  });

  const areaSeriesOptions = (color, extra = {}) => ({
    ...seriesBase(color),
    lineColor: color,
    topColor: withAlpha(color, 0.2),
    bottomColor: withAlpha(color, 0),
    ...extra,
  });

  const lineSeriesOptions = (color, { dashed = false, ...extra } = {}) => ({
    ...seriesBase(color),
    color,
    lineStyle: dashed ? LINE_DASHED : LINE_SOLID,
    ...extra,
  });

  const compactCharts = window.matchMedia("(max-width: 640px)");
  const chartHeightFor = (height) => (compactCharts.matches ? Math.min(height, 220) : height);

  const ensureChart = (id, setupFn, height = 280) => {
    const host = $(id);
    if (!host || !window.LightweightCharts) return null;
    if (host.clientWidth === 0) return null;
    let entry = state.charts[id];
    if (!entry) {
      host.textContent = "";
      const fitted = chartHeightFor(height);
      host.style.height = `${fitted}px`;
      const chart = window.LightweightCharts.createChart(host, {
        ...chartOptions(fitted),
        width: host.clientWidth,
      });
      const series = setupFn(chart);
      const ro = new ResizeObserver(() => {
        if (host.clientWidth > 0) chart.applyOptions({ width: host.clientWidth });
      });
      ro.observe(host);
      entry = { chart, series, ro, fitted: false, host, height };
      state.charts[id] = entry;
    }
    return entry;
  };

  compactCharts.addEventListener("change", () => {
    for (const entry of Object.values(state.charts)) {
      if (!entry.host) continue;
      const fitted = chartHeightFor(entry.height);
      entry.host.style.height = `${fitted}px`;
      entry.chart.applyOptions({ height: fitted });
    }
  });

  const renderLegend = (id, items) => {
    const host = $(id);
    if (!host) return;
    host.textContent = "";
    for (const item of items) {
      const wrap = el("span", "leg-item");
      if (item.color) {
        const sw = el("span", item.dashed ? "leg-swatch dashed" : "leg-swatch");
        if (item.dashed) sw.style.borderTopColor = item.color;
        else sw.style.background = item.color;
        wrap.append(sw);
      }
      wrap.append(el("span", "leg-label", item.label));
      if (item.explain) wrap.append(explain(item.explain, item.label));
      wrap.append(el("span", `leg-val ${item.tone || ""}`.trim(), item.value));
      host.append(wrap);
    }
  };

  const makeKpi = (label, value, sub, options = {}) => {
    const card = el("div", options.hero ? "kpi-card kpi-hero" : "kpi-card");
    const top = el("div", "kpi-top");
    const name = el("span", "kpi-name");
    name.append(el("span", "kpi-label", label));
    if (options.explain) name.append(explain(options.explain, label));
    top.append(name);
    if (options.badgeText) top.append(badge(options.badgeText, options.badgeKind || "neutral"));
    const tone = options.tone === "up" || options.tone === "dn" ? options.tone : "";
    card.append(top, el("div", `kpi-val ${tone}`.trim(), value));
    if (sub != null) card.append(el("div", "kpi-sub", sub));
    return card;
  };

  const buildTable = (headers, rows, emptyMsg = "Nothing here yet.") => {
    if (!rows.length) return emptyState(emptyMsg);
    const tbl = el("table");
    const thead = el("thead");
    const hr = el("tr");
    for (const h of headers) {
      const th = el("th", h.num ? "num" : "");
      if (h.explain) th.append(term(h.label, h.explain));
      else th.textContent = h.label;
      hr.append(th);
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
          if (cell.cls) td.classList.add(...cell.cls.split(" ").filter(Boolean));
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

  const renderHBarList = (host, items, fillClass = "") => {
    host.textContent = "";
    if (!items.length) {
      host.append(emptyState("Nothing here yet."));
      return;
    }
    const maxV = Math.max(...items.map((x) => x.value), 1);
    const list = el("div", "hbar-list");
    for (const item of items) {
      const row = el("div", "hbar-item");
      row.append(el("span", "hbar-label", item.label));
      const track = el("div", "bar-track");
      const fill = el("div", `bar-fill ${item.color ? "solid" : item.fillClass || fillClass}`.trim());
      if (item.color) fill.style.setProperty("--fill", item.color);
      fill.style.width = `${Math.max(2, (100 * item.value) / maxV)}%`;
      track.append(fill);
      row.append(track, el("span", "hbar-value", item.display != null ? item.display : fmtNum(item.value)));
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

  const plainHalt = (reason) => {
    const text = String(reason || "");
    let m = /drawdown: equity ([\d.]+) < floor ([\d.]+) \((\d+)% below peak ([\d.]+)\)/.exec(text);
    if (m) {
      return `Its value fell to ${fmtUsd(Number(m[1]))}, below its stop at ${fmtUsd(Number(m[2]))} (${m[3]}% under its high of ${fmtUsd(Number(m[4]))}), so it stopped itself. It stays stopped until it's restarted by hand.`;
    }
    m = /daily_loss: equity ([\d.]+) < day floor ([\d.]+) \((\d+)% below ([\d.]+)\)/.exec(text);
    if (m) {
      return `It lost too much in one day: from ${fmtUsd(Number(m[4]))} at the start of the day to ${fmtUsd(Number(m[1]))}, below its stop at ${fmtUsd(Number(m[2]))}, so it stopped itself.`;
    }
    m = /reconcile_drift: (\d+) consecutive checks/.exec(text);
    if (m) {
      return `Its records and Kalshi's disagreed ${m[1]} checks in a row, so it stopped to be safe.`;
    }
    m = /drawdown: equity ([\d.]+) is more than (\d+)% below peak ([\d.]+)/.exec(text);
    if (m) {
      return `Its value fell to ${fmtUsd(Number(m[1]))}, more than ${m[2]}% below its high of ${fmtUsd(Number(m[3]))}, so it stopped itself to limit losses.`;
    }
    m = /daily loss: equity ([\d.]+) vs ([\d.]+) at start of day/.exec(text);
    if (m) {
      return `It lost too much in one day (from ${fmtUsd(Number(m[2]))} at the start of the day to ${fmtUsd(Number(m[1]))}), so it stopped itself.`;
    }
    if (/ledger and exchange disagree/.test(text)) {
      return "Its records and the exchange's disagreed two checks in a row, so it stopped to be safe.";
    }
    if (/drawdown floor/i.test(text)) {
      const byHand = /halted per /i.test(text) ? "It was paused by hand after" : "It stopped because";
      const approval = /explicit approval/i.test(text) ? " It restarts only with explicit approval." : "";
      return `${byHand} losses reached the account's loss limit.${approval}`;
    }
    return null;
  };

  const engineWords = Object.freeze({ lip: "Liquidity rewards", wth: "Weather", cry: "Crypto", cls: "Selling what it holds" });

  const views = new Map();

  const registerView = (name, view) => {
    views.set(name, view);
  };

  window.PM = {
    state,
    $,
    el,
    palette,
    withAlpha,
    fmtUsd,
    fmtSignedUsd,
    fmtPct,
    wholePct,
    fmtCents,
    fmtBidAsk,
    fmtOdds,
    fmtMispricing,
    fmtPrice,
    fmtNum,
    fmtDuration,
    feedStoppedFor,
    fmtTs,
    fmtClock,
    toneCls,
    badge,
    statusChip,
    explain,
    term,
    emptyState,
    keepScroll,
    dedupeSeries,
    filterByTimeframe,
    areaSeriesOptions,
    lineSeriesOptions,
    ensureChart,
    renderLegend,
    makeKpi,
    buildTable,
    renderHBarList,
    plainHalt,
    engineWords,
    syncSeg,
    wireTimeframeSeg,
    views,
    registerView,
  };
})();
