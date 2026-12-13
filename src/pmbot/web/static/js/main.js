(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtPrice, fmtNum, fmtClock, syncSeg, views } = PM;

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

  const renderActiveTab = () => {
    requestAnimationFrame(() => {
      const view = views.get(state.tab);
      if (view) view.render();
    });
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

    for (const view of views.values()) {
      if (view.wire) view.wire();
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
        const view = views.get(state.tab);
        if (view && view.onPulse) view.onPulse();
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

  PM.switchTab = switchTab;
  PM.renderActiveTab = renderActiveTab;

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
