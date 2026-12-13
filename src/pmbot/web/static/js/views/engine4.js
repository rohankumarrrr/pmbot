(() => {
  "use strict";

  const PM = window.PM;
  const { state, $, el, fmtPct, fmtNum, fmtClock, toneCls, badge, makeKpi, buildTable, emptyState } = PM;

  const CITY_BY_ICAO = Object.freeze({
    KNYC: "New York City",
    KMDW: "Chicago",
    KMIA: "Miami",
    KAUS: "Austin",
    KLAX: "Los Angeles",
    KDEN: "Denver",
    KPHL: "Philadelphia",
    KATL: "Atlanta",
    KBOS: "Boston",
    KDFW: "Dallas",
    KDCA: "Washington DC",
    KEWR: "Newark",
    KHOU: "Houston",
    KLAS: "Las Vegas",
    KMSP: "Minneapolis",
    KMSY: "New Orleans",
    KOKC: "Oklahoma City",
    KPHX: "Phoenix",
    KSAN: "San Diego",
    KSAT: "San Antonio",
    KSDF: "Louisville",
    KSEA: "Seattle",
    KSFO: "San Francisco",
    KTTN: "Trenton",
  });

  const STATE_WORDS = Object.freeze({
    dead: "Ruled out",
    locked: "Already happened",
    open: "Undecided",
  });

  const EXPLAIN = Object.freeze({
    all: "Every bet the bot suggested. It only suggests one when our odds for a side are at least 85%, and offers to buy that side a couple of cents below our odds. The other three tiles split these by how decided the day already was.",
    dead: "The day's high has already gone past the line, so this outcome can no longer happen. We bet against it.",
    locked: "The day's high has already reached the line, so this outcome is already certain. We bet on it.",
    open: "The day isn't over and nothing is decided yet. Our odds come from the forecast and how much the temperature can still move.",
    counts: "How many of the city's markets were in each state at some point today. A market that was undecided this morning and got ruled out later counts in both.",
    gap: "The biggest distance between Kalshi's price and our odds across this city's markets today, in cents per $1 contract.",
    odds: "Our estimate of the chance that Yes wins, from the sensor reading so far and the forecast.",
    kalshi: "Kalshi's best buy and sell prices for Yes, per $1 contract. 62¢ means the market gives Yes about a 62% chance.",
    mispricing: "How far Kalshi's price (the middle of its buy and sell prices) sat from our odds, in cents per $1 contract.",
    suggested: "Only for strong favorites, 85% or more by our odds: a waiting buy order a couple of cents below our odds. Blank means no bet.",
    high: "The highest temperature the airport's official sensor has read so far today.",
    forecast: "The highest temperature the National Weather Service forecast expects for the rest of today.",
  });

  const cityName = (icao) => CITY_BY_ICAO[icao] || icao;

  const trimDecimal = (n) => (Number.isInteger(n) ? String(n) : n.toFixed(1));

  const fmtCentsPlain = (p) => (p == null ? "--" : `${trimDecimal(Math.round(Number(p) * 1000) / 10)}¢`);

  const fmtBidAsk = (bid, ask) =>
    bid == null || ask == null ? "--" : `${trimDecimal(Math.round(Number(bid) * 1000) / 10)}–${fmtCentsPlain(ask)}`;

  const fmtOdds = (p) => (p == null ? "--" : `${trimDecimal(Math.round(Number(p) * 1000) / 10)}%`);

  const fmtTemp = (v) => (v == null ? "--" : `${Number(v).toFixed(1)}°F`);

  const fmtMispricing = (edge) => {
    if (edge == null) return "--";
    const cents = Math.abs(Number(edge)) * 100;
    if (cents < 0.05) return "None";
    return `${trimDecimal(Math.round(cents * 10) / 10)}¢ too ${Number(edge) < 0 ? "high" : "low"}`;
  };

  const fmtDay = (isoDate) => {
    if (!isoDate) return "today";
    const d = new Date(`${isoDate}T12:00:00`);
    if (Number.isNaN(d.getTime())) return isoDate;
    return d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  };

  const keepScroll = (host, build) => {
    const left = host.scrollLeft;
    const top = host.scrollTop;
    host.textContent = "";
    host.append(build());
    host.scrollLeft = left;
    host.scrollTop = top;
  };

  const accuracyTile = (label, bucket, options) => {
    const settled = Number(bucket.settled || 0);
    const value = settled ? `${fmtNum(bucket.wins || 0)} of ${fmtNum(settled)}` : "None yet";
    const card = makeKpi(label, value, "", options);
    const sub = el("div", "kpi-sub");
    if (!settled) {
      sub.textContent = "No settled markets in this group yet";
    } else {
      sub.append(
        el("span", null, `Right ${fmtPct(bucket.win_rate)} of the time · return `),
        el("span", `e4-return ${toneCls(bucket.roi_pct)}`, fmtPct(bucket.roi_pct, true))
      );
    }
    card.append(sub);
    return card;
  };

  const renderKpis = (acc) => {
    const host = $("e4-kpis");
    host.textContent = "";
    host.append(
      accuracyTile("All suggested bets", acc.favorite_maker || {}, {
        explain: EXPLAIN.all,
        badgeText: "Simulated",
        badgeKind: "sim",
        hero: true,
      }),
      accuracyTile("Already ruled out", acc.dead || {}, { explain: EXPLAIN.dead }),
      accuracyTile("Already happened", acc.locked || {}, { explain: EXPLAIN.locked }),
      accuracyTile("Still undecided", acc.open || {}, { explain: EXPLAIN.open })
    );
  };

  const renderKey = () => {
    const host = $("e4-key");
    if (!host || host.childElementCount) return;
    const sofar = el("span", "e4-key-item");
    sofar.append(el("span", "e4-key-dot"), el("span", null, "High so far"));
    const ahead = el("span", "e4-key-item");
    ahead.append(el("span", "e4-key-bar"), el("span", null, "Forecast for the rest of today"));
    host.append(sofar, ahead);
  };

  const renderCities = (e4) => {
    const cities = e4.cities || [];
    $("e4-cities-title").textContent = cities.length ? `Today's ${cities.length} cities` : "Today's cities";
    const lastTs = Math.max(0, ...cities.map((c) => Number(c.last_ts || 0)));
    $("e4-date-sub").textContent = `${fmtDay(e4.target_date)}${lastTs ? `, updated ${fmtClock(lastTs)}` : ""}. The highest temperature each airport sensor has read so far, next to the forecast for the rest of the day.`;

    const grid = $("e4-city-grid");
    grid.textContent = "";
    if (!cities.length) {
      grid.append(emptyState("No weather readings for today yet."));
      return;
    }

    const temps = [];
    for (const c of cities) {
      if (c.observed_max_f != null) temps.push(Number(c.observed_max_f));
      if (c.forecast_rem_max_f != null) temps.push(Number(c.forecast_rem_max_f));
    }
    const lo = temps.length ? Math.floor(Math.min(...temps) / 5) * 5 - 5 : 0;
    const hi = temps.length ? Math.ceil(Math.max(...temps) / 5) * 5 + 5 : 100;
    const at = (v) => `${(100 * (v - lo)) / (hi - lo || 1)}%`;

    const sorted = [...cities].sort((a, b) => cityName(a.icao).localeCompare(cityName(b.icao)));
    for (const c of sorted) {
      const card = el("div", "e4-city");

      const head = el("div", "e4-city-head");
      const name = el("div", "e4-city-name");
      name.append(el("span", "e4-city-label", cityName(c.icao)), el("span", "e4-icao", c.icao));
      head.append(name);

      const figs = el("div", "e4-city-figs");
      const obs = el("div", "e4-fig");
      obs.append(
        el("span", "e4-fig-label", "High so far"),
        c.observed_max_f != null ? el("span", "e4-fig-val", fmtTemp(c.observed_max_f)) : el("span", "e4-fig-none", "No reading yet")
      );
      const fc = el("div", "e4-fig e4-fig-right");
      fc.append(
        el("span", "e4-fig-label", "Forecast high"),
        c.forecast_rem_max_f != null ? el("span", "e4-fig-val", fmtTemp(c.forecast_rem_max_f)) : el("span", "e4-fig-none", "No forecast")
      );
      figs.append(obs, fc);

      const track = el("div", "e4-track");
      const o = c.observed_max_f != null ? Number(c.observed_max_f) : null;
      const f = c.forecast_rem_max_f != null ? Number(c.forecast_rem_max_f) : null;
      track.dataset.explain = `${cityName(c.icao)}: high so far ${fmtTemp(o)}, forecast for the rest of today ${fmtTemp(f)}.`;
      if (o != null && f != null && f > o) {
        const ahead = el("span", "e4-track-ahead");
        ahead.style.left = at(o);
        ahead.style.width = `calc(${at(f)} - ${at(o)})`;
        track.append(ahead);
      }
      if (f != null) {
        const tick = el("span", "e4-track-fcst");
        tick.style.left = at(f);
        track.append(tick);
      }
      if (o != null) {
        const dot = el("span", "e4-track-dot");
        dot.style.left = at(o);
        track.append(dot);
      }

      const foot = el("div", "e4-city-foot");
      const parts = [];
      if (c.dead_tickers) parts.push(`${fmtNum(c.dead_tickers)} ruled out`);
      if (c.locked_tickers) parts.push(`${fmtNum(c.locked_tickers)} already happened`);
      parts.push(`${fmtNum(c.open_tickers || 0)} undecided`);
      const states = el("span", "e4-city-states", `Markets: ${parts.join(" · ")}`);
      states.dataset.explain = EXPLAIN.counts;
      const gap = el("span", "e4-city-gap", `Biggest mispricing ${fmtCentsPlain(c.max_abs_edge)}`);
      gap.dataset.explain = EXPLAIN.gap;
      foot.append(states, gap);

      card.append(head, figs, track, foot);
      grid.append(card);
    }
  };

  const resultBadge = (s) => {
    if (s.result === "yes" || s.result === "no") {
      const ended = s.result === "yes" ? "Ended Yes" : "Ended No";
      if (!s.recommended_side) return badge(ended, "neutral");
      const won = s.recommended_side === s.result;
      return badge(`${ended} · ${won ? "won" : "lost"}`, won ? "good" : "bad");
    }
    return badge("Not settled", "neutral");
  };

  const suggestedText = (s) => (s.recommended_side ? `${s.recommended_side === "yes" ? "Yes" : "No"} at ${fmtCentsPlain(s.recommended_price)}` : null);

  const signalCard = (s) => {
    const card = el("div", "e4-card");
    const top = el("div", "e4-card-row");
    const name = el("span", "e4-card-name");
    name.append(el("span", "e4-card-city", cityName(s.icao)), el("span", "e4-card-ticker", s.ticker));
    top.append(name, el("span", "e4-card-right", fmtMispricing(s.edge)));
    const odds = el("div", "e4-card-row");
    odds.append(
      el("span", "e4-card-detail", `Our odds ${fmtOdds(s.fair_prob)} vs Kalshi ${fmtBidAsk(s.market_bid, s.market_ask)}`),
      badge(STATE_WORDS[s.hard_state] || String(s.hard_state || "--"), "neutral")
    );
    const temps = el("div", "e4-card-detail", `High so far ${fmtTemp(s.observed_max_f)} · forecast high ${fmtTemp(s.forecast_rem_max_f)}`);
    const bet = el("div", "e4-card-row");
    const suggested = suggestedText(s);
    bet.append(el("span", "e4-card-foot", suggested ? `Suggested bet: ${suggested}` : "No bet suggested"), resultBadge(s));
    card.append(top, odds, temps, bet);
    return card;
  };

  const renderSignals = (e4) => {
    const sub = $("e4-signals-sub");
    if (sub) sub.textContent = `Markets for ${fmtDay(e4.target_date)} where Kalshi's price sits furthest from our odds. Most get no bet: the bot only bets on strong favorites.`;
    const signals = e4.signals || [];
    keepScroll($("e4-signals-table"), () => {
      const table = buildTable(
        [
          { label: "Market" },
          { label: "City" },
          { label: "High so far", num: true, explain: EXPLAIN.high },
          { label: "Forecast high", num: true, explain: EXPLAIN.forecast },
          { label: "Status" },
          { label: "Our odds", num: true, explain: EXPLAIN.odds },
          { label: "Kalshi's price", num: true, explain: EXPLAIN.kalshi },
          { label: "Mispricing", num: true, explain: EXPLAIN.mispricing },
          { label: "Suggested bet", explain: EXPLAIN.suggested },
          { label: "Result" },
        ],
        signals.map((s) => [
          { text: s.ticker, cls: "ticker" },
          cityName(s.icao),
          fmtTemp(s.observed_max_f),
          fmtTemp(s.forecast_rem_max_f),
          badge(STATE_WORDS[s.hard_state] || String(s.hard_state || "--"), "neutral"),
          fmtOdds(s.fair_prob),
          fmtBidAsk(s.market_bid, s.market_ask),
          fmtMispricing(s.edge),
          suggestedText(s) || { text: "None", cls: "e4-none" },
          resultBadge(s),
        ]),
        "No weather markets for today yet."
      );
      if (!signals.length) return table;
      table.classList.add("e4-wide");
      const list = el("div", "e4-cards");
      list.append(...signals.map(signalCard));
      const both = document.createDocumentFragment();
      both.append(table, list);
      return both;
    });
  };

  const renderEngine4 = () => {
    const snap = state.snapshot;
    if (!snap || !snap.sbe) return;
    const e4 = snap.sbe.engine4_weather || {};
    renderKpis(e4.accuracy || {});
    renderKey();
    renderCities(e4);
    renderSignals(e4);
  };

  PM.registerView("engine4", { render: renderEngine4 });
})();
