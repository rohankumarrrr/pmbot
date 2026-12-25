(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtPrice, fmtNum, fmtClock, feedStoppedFor, syncSeg, views } = PM;

  const PRICE_FLASH_MS = 600;
  const TIP_MARGIN = 8;
  const TIP_GAP = 8;
  const STALE_AFTER_MS = 20000;
  const STALE_ON_RETURN_MS = 5000;
  const WATCHDOG_MS = 10000;
  const RETRY_MS = 5000;
  const EDGE_SLACK = 2;
  const FADING = ".edge-fade, .table-wrap, .seg";
  const TIP_BUTTONS = ".explain-dot, .conn-dot";
  const compactChrome = window.matchMedia("(max-width: 640px), (hover: none) and (pointer: coarse) and (max-height: 500px)");
  const calmMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  const CONNECTION_WORDS = {
    connecting: "Connecting",
    live: "Live · updates every 2s",
    reconnecting: "Reconnecting",
    offline: "Offline",
  };

  const SERVICE_WORDS = {
    inactive: "stopped",
    failed: "failed",
    activating: "starting",
    deactivating: "stopping",
    reloading: "restarting",
  };

  const PRACTICE_BOTS = [
    {
      label: "Shadow engine",
      unit: "pmbot-sbe-shadow",
      tab: "engine1",
      explain: "Practice. Runs the strategies against Kalshi's live market data with simulated orders. No money is used.",
    },
    {
      label: "Twin",
      unit: "pmbot-twin",
      tab: "fleet",
      bot: "twin",
      explain: "Practice. A copy of the old real-money bot at its size, with simulated orders.",
    },
    {
      label: "Paper",
      unit: "pmbot-paper",
      tab: "fleet",
      bot: "paper",
      explain: "Practice. A fully simulated bot with a practice bankroll. No real money.",
    },
    {
      label: "Demo",
      unit: "pmbot-demo",
      tab: "fleet",
      bot: "demo",
      explain: "Practice. Trades on Kalshi's demo exchange, with fake money.",
    },
  ];

  const explainTip = (() => {
    const tip = el("div", "explain-tip");
    tip.id = "explain-tip";
    tip.setAttribute("role", "tooltip");
    let anchor = null;
    let pinned = false;

    const sameText = (text) => Array.from(document.querySelectorAll("[data-explain]")).filter((n) => n.dataset.explain === text);

    const place = () => {
      if (!anchor) return;
      if (!anchor.isConnected) {
        hide();
        return;
      }
      const r = anchor.getBoundingClientRect();
      const vw = document.documentElement.clientWidth;
      const vh = window.innerHeight;
      if (r.bottom < 0 || r.top > vh || (r.width === 0 && r.height === 0)) {
        hide();
        return;
      }
      const tw = tip.offsetWidth;
      const th = tip.offsetHeight;
      const left = Math.max(TIP_MARGIN, Math.min(r.left + r.width / 2 - tw / 2, vw - TIP_MARGIN - tw));
      let top = r.top - TIP_GAP - th;
      if (top < TIP_MARGIN) top = r.bottom + TIP_GAP;
      if (top + th > vh - TIP_MARGIN) top = Math.max(TIP_MARGIN, vh - TIP_MARGIN - th);
      tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
    };

    const release = () => {
      if (!anchor) return;
      if (anchor.matches(TIP_BUTTONS)) anchor.removeAttribute("aria-expanded");
      else if (anchor.getAttribute("aria-describedby") === tip.id) anchor.removeAttribute("aria-describedby");
    };

    const show = (target, pin) => {
      if (anchor !== target) release();
      anchor = target;
      pinned = pin;
      tip.textContent = target.dataset.explain;
      if (target.matches(TIP_BUTTONS)) target.setAttribute("aria-expanded", "true");
      else target.setAttribute("aria-describedby", tip.id);
      tip.classList.add("show");
      place();
    };

    const hide = () => {
      release();
      anchor = null;
      pinned = false;
      tip.classList.remove("show");
    };

    const isTapLike = (ev) =>
      (ev.pointerType && ev.pointerType !== "mouse") || window.matchMedia("(hover: none)").matches || window.innerWidth <= 640;

    const actsOnItsOwn = (node) => !node.matches(TIP_BUTTONS) && node.matches("button, a, input, select, textarea, [role='button'], [data-tab], [data-jump]");

    const onClick = (ev) => {
      const dot = ev.target.closest(TIP_BUTTONS);
      if (dot) {
        ev.preventDefault();
        ev.stopPropagation();
        if (anchor === dot && pinned) hide();
        else show(dot, true);
        return;
      }
      const target = ev.target.closest("[data-explain]");
      if (target && !actsOnItsOwn(target) && isTapLike(ev)) {
        if (anchor === target && pinned) hide();
        else show(target, true);
        return;
      }
      if (anchor && !(target && target === anchor)) hide();
    };

    const capture = () => {
      if (!anchor) return null;
      const all = sameText(anchor.dataset.explain);
      return {
        text: anchor.dataset.explain,
        index: all.indexOf(anchor),
        pinned,
        focused: document.activeElement === anchor,
      };
    };

    const restore = (kept) => {
      if (!kept) return;
      if (anchor && anchor.isConnected) {
        place();
        return;
      }
      const replacement = sameText(kept.text)[kept.index] || null;
      if (!replacement) {
        hide();
        return;
      }
      if (kept.focused && (!document.activeElement || document.activeElement === document.body)) {
        replacement.focus({ preventScroll: true });
      }
      show(replacement, kept.pinned);
    };

    const wire = () => {
      document.body.append(tip);
      document.addEventListener("pointerover", (ev) => {
        if (ev.pointerType !== "mouse") return;
        const target = ev.target.closest("[data-explain]");
        if (target && target !== anchor) show(target, false);
      });
      document.addEventListener("pointerout", (ev) => {
        if (ev.pointerType !== "mouse" || !anchor || pinned) return;
        if (ev.relatedTarget && anchor.contains(ev.relatedTarget)) return;
        if (!anchor.contains(ev.target)) return;
        if (document.activeElement === anchor && anchor.matches(":focus-visible")) return;
        hide();
      });
      document.addEventListener("focusin", (ev) => {
        const target = ev.target.closest && ev.target.closest("[data-explain]");
        if (target && target.matches(":focus-visible")) show(target, false);
      });
      document.addEventListener("focusout", (ev) => {
        if (anchor && ev.target === anchor) hide();
      });
      document.addEventListener("click", onClick, true);
      document.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape" && anchor) hide();
      });
      window.addEventListener("scroll", place, { capture: true, passive: true });
      window.addEventListener("resize", place, { passive: true });
    };

    return { wire, capture, restore, hide };
  })();

  const renderView = (fn) => {
    const kept = explainTip.capture();
    fn();
    explainTip.restore(kept);
  };

  const describeConnection = () => {
    const dot = $("conn-dot");
    if (!dot) return;
    const kind = dot.dataset.state || "connecting";
    const synced = state.pulse && state.pulse.ts ? ` Last update ${fmtClock(state.pulse.ts)}.` : "";
    const words = `${CONNECTION_WORDS[kind] || CONNECTION_WORDS.connecting}.${synced}`;
    dot.dataset.explain = words;
    dot.setAttribute("aria-label", `Connection: ${words}`);
  };

  const setConnection = (kind) => {
    const pill = $("conn-pill");
    if (!pill) return;
    pill.dataset.state = kind;
    $("conn-label").textContent = CONNECTION_WORDS[kind] || CONNECTION_WORDS.connecting;
    const dot = $("conn-dot");
    if (dot) dot.dataset.state = kind;
    describeConnection();
  };

  const fadeEdges = (node) => {
    const room = node.scrollWidth - node.clientWidth;
    node.classList.toggle("fade-start", room > EDGE_SLACK && node.scrollLeft > EDGE_SLACK);
    node.classList.toggle("fade-end", room > EDGE_SLACK && room - node.scrollLeft > EDGE_SLACK);
  };

  const fadeAll = (root) => {
    for (const node of root.querySelectorAll(FADING)) fadeEdges(node);
  };

  const placeChrome = () => {
    const real = $("fpill-real");
    const side = $("topbar-side");
    if (!real || !side) return;
    if (compactChrome.matches) {
      $("brand-status").prepend(real);
      $("phone-status").append(side);
    } else {
      $("fleet-pills").prepend(real);
      $("topbar").append(side);
    }
    fadeAll(document);
  };

  const goTo = (tab, bot) => {
    if (bot) state.fleetBot = bot;
    switchTab(tab);
  };

  const buildFleetPills = () => {
    const host = $("fleet-pills");
    if (!host) return;
    host.textContent = "";
    const real = el("button", "fpill fpill-real");
    real.type = "button";
    real.id = "fpill-real";
    real.dataset.state = "checking";
    real.dataset.explain = "Your real-money account on Kalshi. Checking its state.";
    real.append(el("span", "fpill-text", "Real money: checking"));
    real.addEventListener("click", () => goTo("fleet", real.dataset.bot || "sbe_live"));
    host.append(real, el("span", "fleet-group-label", "Practice"));
    for (const bot of PRACTICE_BOTS) {
      const pill = el("button", "fpill");
      pill.type = "button";
      pill.id = `fpill-${bot.unit}`;
      pill.dataset.explain = bot.explain;
      pill.append(el("i", "dot dot-dim"), el("span", "fpill-text", bot.label));
      pill.addEventListener("click", () => goTo(bot.tab, bot.bot));
      host.append(pill);
    }
  };

  const updateFleetPills = (pulse, snapshot) => {
    if (!snapshot) return;
    const services = Object.fromEntries(((pulse && pulse.services) || []).map((s) => [s.unit, s.active_state]));
    const fleetNow = (snapshot && snapshot.fleet) || {};
    for (const bot of PRACTICE_BOTS) {
      const pill = $(`fpill-${bot.unit}`);
      if (!pill) continue;
      const svc = services[bot.unit];
      const running = svc === "active";
      const halted = running && bot.bot && (fleetNow[bot.bot] || {}).status === "halted";
      const words = halted ? "halted" : running ? "" : SERVICE_WORDS[svc] || (svc ? svc : "unknown");
      pill.querySelector(".dot").className = `dot ${halted ? "dot-bad" : running ? "dot-good" : svc === "failed" ? "dot-bad" : svc ? "dot-warn" : "dot-dim"}`;
      pill.querySelector(".fpill-text").textContent = words ? `${bot.label}: ${words}` : bot.label;
      pill.dataset.explain = `${bot.explain} ${halted ? "Its program is running, but the bot has halted itself and isn't trading." : running ? "Running now." : `Service ${words}.`}`;
    }

    const real = $("fpill-real");
    if (!real) return;
    const fleet = (snapshot && snapshot.fleet) || {};
    const reading = realMoneyReading(fleet.sbe_live, services["pmbot-sbe-live"]) || oldRealMoneyReading(fleet.live);
    if (!reading) return;
    real.dataset.state = reading.state;
    real.dataset.bot = reading.bot;
    real.querySelector(".fpill-text").textContent = `Real money: ${reading.word}`;
    real.dataset.explain = reading.explain;
  };

  const REAL_BOT = "Your real-money bot, trading its own Kalshi subaccount.";

  const realMoneyReading = (bot, svc) => {
    if (!bot || bot.available === false) return null;
    const read = (state, word, explainText) => ({ bot: "sbe_live", state, word, explain: `${REAL_BOT} ${explainText}` });
    if (bot.status === "halted") return read("halted", "halted", PM.plainHalt(bot.halted_reason) || `It stopped itself${bot.halted_reason ? `: ${bot.halted_reason}` : "."}`);
    if (svc && svc !== "active" && svc !== "unknown") {
      const down = svc === "failed" || svc === "inactive";
      return read(down ? "halted" : "stale", SERVICE_WORDS[svc] || svc, `Its program is ${SERVICE_WORDS[svc] || svc}, so it isn't trading right now.`);
    }
    if (bot.status === "stale") return read("stale", "not updating", "Its records haven't updated in over 5 minutes.");
    if (bot.status === "running") return read("trading", "trading", "It's trading now.");
    return read(String(bot.status || "unknown"), String(bot.status || "unknown"), `Its state is "${bot.status || "unknown"}".`);
  };

  const oldRealMoneyReading = (live) => {
    if (!live) return null;
    const status = live.status || "unknown";
    const word = status === "halted" ? "halted" : status === "running" ? "trading" : status;
    const explainText =
      status === "halted"
        ? `Your real-money account on Kalshi. Live trading is paused${live.halted_reason ? `: ${live.halted_reason}` : "."}`
        : status === "running"
          ? "Your real-money account on Kalshi. The bot is trading it now."
          : `Your real-money account on Kalshi. Its state is "${status}".`;
    return { bot: "live", state: word, word, explain: explainText };
  };

  const updatePrices = (pulse) => {
    const cf = pulse.cf_latest || {};
    for (const idx of ["BRTI", "ETHUSD_RTI", "SOLUSD_RTI"]) {
      const node = $(`tick-${idx}`);
      const tick = cf[idx];
      if (!node || !tick) continue;
      const px = Number(tick.price);
      const prev = state.prevPrices[idx];
      node.textContent = fmtPrice(px);
      const chip = node.closest(".tick-chip");
      const stopped = feedStoppedFor(tick.ts, pulse);
      chip.liveExplain ??= chip.dataset.explain;
      chip.dataset.explain = stopped ? `Last price before updates stopped, ${stopped} ago. Opens Crypto bets.` : chip.liveExplain;
      if (stopped) chip.dataset.old = "";
      else delete chip.dataset.old;
      if (prev != null && px !== prev) {
        node.classList.remove("flash-up", "flash-dn");
        node.classList.add(px > prev ? "flash-up" : "flash-dn");
        clearTimeout(node.flashTimer);
        node.flashTimer = setTimeout(() => node.classList.remove("flash-up", "flash-dn"), PRICE_FLASH_MS);
      }
      state.prevPrices[idx] = px;
    }
  };

  const updateTopbar = (pulse, snapshot) => {
    if (!pulse) return;
    $("last-sync").textContent = fmtClock(pulse.ts);
    describeConnection();
    updatePrices(pulse);
    const hb = pulse.heartbeat;
    if (hb) {
      const stopped = feedStoppedFor(hb.ts, pulse);
      $("wire-eps").textContent = stopped ? `No updates for ${stopped}` : `${fmtNum(Math.round(hb.events_per_sec || 0))} updates/s`;
      $("wire-p50").textContent = hb.wire_p50_ms != null && !stopped ? `${Math.round(Number(hb.wire_p50_ms))} ms delay` : "delay unknown";
    }
    updateFleetPills(pulse, snapshot);
  };

  const activeView = () => document.querySelector(".view.active");

  let pendingFrame = 0;

  const renderActiveTab = () => {
    cancelAnimationFrame(pendingFrame);
    pendingFrame = requestAnimationFrame(() => {
      const view = views.get(state.tab);
      if (view) renderView(view.render);
      const section = activeView();
      if (section) fadeAll(section);
    });
  };

  const tabButtons = () => Array.from(document.querySelectorAll(".tab"));

  const revealTab = (btn, smooth) => {
    const strip = btn.parentElement;
    if (!strip || strip.scrollWidth <= strip.clientWidth + EDGE_SLACK) return;
    const stripBox = strip.getBoundingClientRect();
    const box = btn.getBoundingClientRect();
    const centred = strip.scrollLeft + box.left + box.width / 2 - (stripBox.left + stripBox.width / 2);
    const left = Math.max(0, Math.min(centred, strip.scrollWidth - strip.clientWidth));
    if (Math.abs(left - strip.scrollLeft) < 1) return;
    strip.scrollTo({ left, behavior: smooth && !calmMotion.matches ? "smooth" : "auto" });
  };

  const activeTabButton = () => tabButtons().find((btn) => btn.dataset.tab === state.tab);

  const switchTab = (tabName) => {
    if (!views.has(tabName)) return;
    state.tab = tabName;
    explainTip.hide();
    for (const btn of tabButtons()) {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      if (active) {
        btn.setAttribute("aria-current", "page");
        revealTab(btn, true);
      } else {
        btn.removeAttribute("aria-current");
      }
    }
    for (const sec of document.querySelectorAll(".view")) {
      sec.classList.toggle("active", sec.id === `view-${tabName}`);
    }
    renderActiveTab();
  };

  const wireChrome = () => {
    placeChrome();
    compactChrome.addEventListener("change", () => {
      placeChrome();
      const btn = activeTabButton();
      if (btn) revealTab(btn, false);
    });
    document.addEventListener(
      "scroll",
      (ev) => {
        const node = ev.target;
        if (node instanceof Element && node.matches(FADING)) fadeEdges(node);
      },
      { capture: true, passive: true },
    );
    window.addEventListener("resize", () => fadeAll(document), { passive: true });
  };

  const wireControls = () => {
    explainTip.wire();
    buildFleetPills();
    wireChrome();

    for (const btn of tabButtons()) {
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
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      const t = ev.target;
      if (t && (["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName) || t.isContentEditable)) return;
      if (!/^[1-9]$/.test(ev.key)) return;
      const btn = tabButtons()[Number(ev.key) - 1];
      if (btn) switchTab(btn.dataset.tab);
    });
  };

  const onStarting = (health) => {
    const lead = health.last_error
      ? `Couldn't read the bots' records yet (${health.last_error}). Trying again.`
      : "Starting up: reading the bots' records, which can take a few minutes.";
    const words = `${lead} ${state.snapshot ? "The figures below are from before the restart." : "The page fills in by itself."}`;
    const note = $("starting-note");
    if (note.textContent !== words) note.textContent = words;
    note.hidden = false;
  };

  const onSnapshot = (data) => {
    $("starting-note").hidden = true;
    state.snapshot = data;
    if (data.pulse) state.pulse = data.pulse;
    updateTopbar(state.pulse, state.snapshot);
    renderActiveTab();
  };

  const link = { stream: null, heardAt: 0, retry: 0 };

  const heard = () => {
    link.heardAt = Date.now();
  };

  const streamOpen = () => Boolean(link.stream) && link.stream.readyState === EventSource.OPEN;

  const fetchSnapshot = async () => {
    const askedAt = Date.now();
    try {
      const resp = await fetch("/api/snapshot", { cache: "no-store" });
      const starting = resp.status === 503;
      if (!resp.ok && !starting) throw new Error(`snapshot ${resp.status}`);
      const data = await resp.json();
      if (link.heardAt > askedAt) return;
      heard();
      if (starting) onStarting(data);
      else onSnapshot(data);
    } catch (_err) {
      if (!streamOpen()) setConnection("offline");
    }
  };

  const connectStream = () => {
    if (link.stream) link.stream.close();
    clearTimeout(link.retry);
    const es = new EventSource("/api/stream");
    link.stream = es;
    es.onopen = () => {
      heard();
      setConnection(state.pulse ? "live" : "connecting");
    };
    es.onerror = () => {
      if (link.stream !== es) return;
      if (es.readyState === EventSource.CLOSED) {
        setConnection("offline");
        link.retry = setTimeout(revive, RETRY_MS);
      } else {
        setConnection("reconnecting");
      }
    };
    es.addEventListener("starting", (ev) => {
      heard();
      onStarting(JSON.parse(ev.data));
    });
    es.addEventListener("snapshot", (ev) => {
      let data;
      try {
        data = JSON.parse(ev.data);
      } catch (_err) {
        return;
      }
      heard();
      setConnection("live");
      onSnapshot(data);
    });
    es.addEventListener("pulse", (ev) => {
      try {
        state.pulse = JSON.parse(ev.data);
      } catch (_err) {
        return;
      }
      heard();
      setConnection("live");
      updateTopbar(state.pulse, state.snapshot);
      const view = views.get(state.tab);
      if (view && view.onPulse) renderView(view.onPulse);
    });
  };

  const isStale = (quietMs) => Date.now() - link.heardAt > quietMs || !link.stream || link.stream.readyState === EventSource.CLOSED;

  const revive = (quietMs = STALE_AFTER_MS) => {
    if (document.visibilityState !== "visible" || !isStale(quietMs)) return;
    setConnection("reconnecting");
    fetchSnapshot();
    connectStream();
  };

  const reviveOnReturn = () => revive(STALE_ON_RETURN_MS);

  const wireRevival = () => {
    document.addEventListener("visibilitychange", reviveOnReturn);
    window.addEventListener("pageshow", (ev) => {
      if (ev.persisted) reviveOnReturn();
    });
    window.addEventListener("online", reviveOnReturn);
    window.addEventListener("focus", reviveOnReturn);
    setInterval(revive, WATCHDOG_MS);
  };

  const bootstrap = async () => {
    wireControls();
    setConnection("connecting");
    await fetchSnapshot();
    connectStream();
    wireRevival();
  };

  PM.switchTab = switchTab;
  PM.renderActiveTab = renderActiveTab;

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
