(() => {
  "use strict";

  const PM = window.PM;
  const ENGINE_WORDS = PM.engineWords;
  const { state, $, el, fmtUsd, fmtSignedUsd, toneCls, badge, term, emptyState } = PM;

  const DAY = 86400;
  const FILLS_PREVIEW = 8;

  const ui = { acct: "sbe_live", allFills: false, key: "" };

  const TEXT = {
    side: "Which answer the order bets on. A Yes contract pays $1 if the answer turns out to be yes; a No contract pays $1 if it turns out no.",
    price: "Each contract pays $1 if this side wins. We pay the price when the order fills.",
    contracts: "How many contracts this order still wants to buy.",
    moneyIn: "What we'd pay if this order fills: the price × the contracts.",
    paysIfWins: "Each contract pays $1 if its side wins, so this is the contracts × $1.",
    profit: "What we'd gain if it fills and this side wins: $1 minus the price, for each contract, before any fee.",
    reward: "Kalshi pays traders for keeping orders on the board. This is the bot's own estimate of what this order earns per day while it waits. What Kalshi actually pays can differ.",
    sellSide: "We already hold these contracts. This order offers to sell them.",
    sellPrice: "What we'd get for each contract. One Yes and one No in the same market always pay $1 together, so Kalshi books an offer to sell Yes at 6¢ as a bid to buy No at 94¢. The line under the price shows how the order sits on Kalshi.",
    bringsIn: "What selling these contracts brings in: the sale price × the contracts.",
    paid: "What we paid for these contracts, fees included.",
    worth: "What they're worth at the market's current middle price, halfway between the best offers to buy and to sell. A position with no usable price is counted at what we paid.",
    upDown: "Worth now minus what we paid. It isn't final until the market settles or we sell.",
    paysIfRight: "Each contract pays $1 if this side wins, so this is the contracts × $1.",
    closes: "When the market stops trading. It pays out once the result is known.",
    queue: "When this order was placed, this many contracts at the same price were already waiting ahead of it. They get filled first.",
    pool: "What Kalshi pays per day to everyone keeping orders in this market, shared between them. This is the whole market's pool, not our share.",
    strategy: "Which of the bot's strategies placed the order: liquidity rewards (getting paid to keep orders on the board) or weather (bets on a city's high temperature late in the day).",
    expires: "Each order lapses on its own at this time unless the bot renews it, so nothing is left on the board if the bot stops.",
    kalshiWorth: "Kalshi's own value for the contracts the account holds, read by the bot at each check. It's the figure the bot's safety stops use.",
  };

  const OLD_BOT_NOTE = "Some of its cash was moved out to fund the new bot, so its value isn't its trading result.";

  const REAL_NOW = {
    id: "sbe_live",
    name: "Real money",
    real: true,
    lit: true,
    kind: "Your real-money bot's own Kalshi subaccount.",
    fillsSub: "Orders that got filled on the real-money account.",
  };

  const OLD_REAL = {
    id: "live",
    name: "Old real-money bot",
    real: true,
    retired: true,
    kind: "Real money",
    about: "no longer trading",
    fillsSub: "Orders that got filled on the old real-money account.",
  };

  const OLD_REAL_AS_ONLY = {
    id: "live",
    name: "Real money",
    real: true,
    lit: true,
    kind: "The live bot's Kalshi account, with real dollars.",
    fillsSub: "Orders that got filled on the real account.",
  };

  const PRACTICE_FLEET = [
    {
      id: "twin",
      name: "Twin",
      kind: "Practice",
      about: "a copy of the old real-money bot at its size",
      badge: ["Practice", "sim"],
      fillsSub: "Simulated: orders that would have been filled at the old real-money bot's size.",
    },
    {
      id: "demo",
      name: "Demo exchange",
      kind: "Practice",
      about: "Kalshi's demo site, fake money",
      badge: ["Demo exchange, fake money", "sim"],
      fillsSub: "Fills on Kalshi's demo exchange, with fake money.",
    },
    {
      id: "paper",
      name: "Paper",
      kind: "Practice",
      about: "simulated orders, pretend money",
      badge: ["Simulated", "sim"],
      fillsSub: "Simulated: orders that would have been filled.",
    },
  ];

  const SHADOW = {
    id: "shadow",
    name: "Shadow engine",
    kind: "Practice",
    about: "pretend orders against live prices",
    badge: ["Practice", "sim"],
    fillsSub: "Simulated: pretend orders that live prices would have filled, marked at today's prices.",
  };

  const num = (v) => (v == null || Number.isNaN(Number(v)) ? null : Number(v));
  const sumOf = (rows, pick) => rows.reduce((acc, r) => acc + (num(pick(r)) || 0), 0);
  const nowSec = () => Date.now() / 1000;

  const fmtCount = (v) => {
    const n = num(v);
    if (n == null) return "--";
    return n.toLocaleString("en-US", { maximumFractionDigits: Number.isInteger(n) ? 0 : 2 });
  };

  const fmtEach = (p) => {
    const n = num(p);
    if (n == null) return "--";
    const cents = n * 100;
    const whole = Math.round(cents);
    return Math.abs(cents - whole) < 0.05 ? `${whole}¢` : `${cents.toFixed(1)}¢`;
  };

  const sideWord = (s) => (s === "yes" ? "Yes" : s === "no" ? "No" : String(s || "--"));
  const otherSide = (s) => (s === "yes" ? "no" : "yes");

  const ago = (ts) => {
    if (!ts) return "--";
    const s = Math.max(0, nowSec() - ts);
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 2 * DAY) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / DAY)} days ago`;
  };

  const until = (ts) => {
    if (!ts) return "Not known";
    const s = ts - nowSec();
    if (s <= 0) return `Closed ${ago(ts)}`;
    if (s < 3600) return `In ${Math.max(1, Math.floor(s / 60))}m`;
    if (s < 2 * DAY) return `In ${Math.floor(s / 3600)}h`;
    if (s < 60 * DAY) return `In ${Math.floor(s / DAY)} days`;
    return `In ${Math.round(s / (30.44 * DAY))} months`;
  };

  const calendarDay = (ts) => {
    const d = new Date(ts * 1000);
    const sameYear = d.getFullYear() === new Date().getFullYear();
    return d.toLocaleDateString("en-US", sameYear ? { month: "short", day: "numeric" } : { month: "short", day: "numeric", year: "numeric" });
  };

  const counted = (n, one, many) => `${fmtCount(n)} ${Number(n) === 1 ? one : many}`;

  const titleIndex = (snap) => {
    const map = new Map();
    for (const bot of Object.values((snap && snap.fleet) || {})) {
      for (const list of [bot.resting_quotes, bot.open_positions, bot.recent_fills]) {
        for (const r of list || []) {
          if (r && r.ticker && r.title && r.title !== r.ticker) map.set(r.ticker, r.title);
        }
      }
    }
    return map;
  };

  const WRITTEN_DOWN = "status_md_fallback";

  const realTitle = (r) => (r.title && r.title !== r.ticker ? r.title : null);

  const fleetStatus = (b, real, retired) => {
    if (!b || b.available === false) return { word: "No data", dot: "dim" };
    if (retired) return { word: "Retired", dot: "dim" };
    if (b.status === "halted") return { word: "Halted", dot: "bad" };
    if (b.status === "stale") return { word: "Not updating", dot: "warn" };
    if (b.status === "running") return { word: real ? "Trading" : "Running", dot: "good" };
    return { word: String(b.status || "Unknown"), dot: "dim" };
  };

  const fleetAccount = (spec, b) => {
    const bot = b || {};
    const quotes = (bot.resting_quotes || []).map((q) => ({
      ticker: q.ticker,
      title: realTitle(q),
      side: q.side,
      price: num(q.price),
      contracts: num(q.contracts),
      atRisk: num(q.at_risk),
      closing: Boolean(q.closing),
      reward: num(q.reward_day),
      placed: num(q.created_ts),
      expires: num(q.expires_ts),
      engine: q.engine || null,
    }));
    const orders = quotes.filter((q) => !q.closing);
    const closings = quotes.filter((q) => q.closing);
    const knownRewards = quotes.filter((q) => q.reward != null);
    return {
      ...spec,
      shadow: false,
      available: bot.available !== false,
      status: fleetStatus(bot, spec.real, spec.retired),
      halted: bot.status === "halted",
      haltedReason: bot.halted_reason || null,
      equity: num(bot.equity),
      cash: num(bot.cash),
      startedWith: num(bot.initial_bankroll),
      startedTs: num(bot.started_ts),
      source: bot.source || null,
      perOrderRewards: spec.id !== "sbe_live",
      positionsListed: bot.positions_listed !== false,
      fillsPaid: num(bot.fill_notional),
      fillFees: num(bot.fill_fees),
      pastExpiry: num(bot.resting_rows_past_expiry) || 0,
      orders,
      closings,
      ordersCount: num(bot.resting_quotes_count) ?? orders.length,
      closingCount: num(bot.closing_offers_count) ?? closings.length,
      moneyIn: num(bot.resting_at_risk) ?? sumOf(orders, (q) => q.atRisk),
      rewardsDay: knownRewards.length ? sumOf(knownRewards, (q) => q.reward) : quotes.length ? null : 0,
      rewardsFromList: true,
      positions: (bot.open_positions || []).map((p) => ({
        ticker: p.ticker,
        title: realTitle(p),
        side: p.side,
        contracts: num(p.contracts),
        cost: num(p.cost),
        value: num(p.value),
        pnl: num(p.pnl),
        priced: p.priced !== false,
        closes: num(p.close_ts),
      })),
      positionsCount: num(bot.open_positions_count),
      paid: num(bot.open_cost),
      worth: num(bot.open_value),
      upDown: num(bot.unrealized_pnl),
      fills: (bot.recent_fills || []).map((f) => ({
        ts: num(f.ts),
        ticker: f.ticker,
        title: realTitle(f),
        side: f.side,
        price: num(f.price),
        contracts: num(f.contracts),
        fee: num(f.fee) || 0,
        amount: (num(f.price) || 0) * (num(f.contracts) || 0) + (num(f.fee) || 0),
        mark: null,
      })),
      fillsTotal: num(bot.fills_total),
    };
  };

  const shadowAccount = (snap) => {
    const e1 = (snap.sbe && snap.sbe.engine1_lip) || {};
    const titles = titleIndex(snap);
    const services = Object.fromEntries((((state.pulse || snap.pulse || {}).services) || []).map((s) => [s.unit, s.active_state]));
    const svc = services["pmbot-sbe-shadow"];
    const status = svc === "active" ? { word: "Running", dot: "good" } : svc ? { word: svc === "failed" ? "Failed" : "Stopped", dot: svc === "failed" ? "bad" : "warn" } : { word: "Unknown", dot: "dim" };
    const quotes = (e1.active_quotes || []).map((q) => ({
      ticker: q.ticker,
      title: titles.get(q.ticker) || null,
      side: q.side,
      price: num(q.price),
      contracts: num(q.contracts),
      atRisk: num(q.at_risk),
      closing: Boolean(q.closing),
      pool: num(q.reward_day),
      queue: num(q.initial_queue),
      placed: num(q.placed_ts),
    }));
    const orders = quotes.filter((q) => !q.closing);
    const closings = quotes.filter((q) => q.closing);
    return {
      ...SHADOW,
      shadow: true,
      available: Boolean(snap.sbe && snap.sbe.available !== false && snap.sbe.engine1_lip),
      status,
      halted: false,
      haltedReason: null,
      orders,
      closings,
      ordersCount: orders.length,
      closingCount: closings.length,
      moneyIn: sumOf(orders, (q) => q.atRisk),
      rewardsDay: num(e1.pace_est_usd_day),
      rewardsFromList: false,
      positions: null,
      positionsCount: null,
      fillsCount: num(e1.real_fills_count),
      fillsPaid: num(e1.real_fills_notional_usd),
      fillsUpDown: num(e1.real_fills_mtm_usd),
      fills: (e1.fills || [])
        .filter((f) => !f.is_counterfactual)
        .map((f) => ({
          ts: num(f.fill_ts),
          ticker: f.ticker,
          title: titles.get(f.ticker) || null,
          side: f.side,
          price: num(f.price),
          contracts: num(f.contracts),
          fee: 0,
          amount: num(f.notional),
          mark: num(f.mtm_usd),
        })),
      fillsTotal: num(e1.real_fills_count),
    };
  };

  const buildAccounts = (snap) => {
    const fleet = snap.fleet || {};
    const realNow = fleet.sbe_live && fleet.sbe_live.available !== false;
    const realSpecs = realNow ? [REAL_NOW, OLD_REAL] : [OLD_REAL_AS_ONLY];
    return [...[...realSpecs, ...PRACTICE_FLEET].map((spec) => fleetAccount(spec, fleet[spec.id])), shadowAccount(snap)];
  };

  const showing = (listed, total, noun) => (total != null && listed < total ? `Showing ${fmtCount(listed)} of ${counted(total, noun, `${noun}s`)}` : null);

  const ordersPaysIfWin = (a) => sumOf(a.orders, (q) => q.contracts);
  const ordersProfitIfWin = (a) => sumOf(a.orders, (q) => (q.contracts || 0) * (1 - (q.price || 0)));
  const positionsPaysIfRight = (a) => sumOf(a.positions || [], (p) => p.contracts);

  const statusChip = (s) => {
    const chip = el("span", "ord-state");
    chip.append(el("i", `dot dot-${s.dot}`), el("span", null, s.word));
    return chip;
  };

  const fig = (value, words) => {
    const node = el("span", "ord-fig");
    node.append(el("b", null, value), document.createTextNode(` ${words}`));
    return node;
  };

  const tileFigures = (a) => {
    const figs = el("span", "ord-acct-figs");
    const orders = el("span", "ord-acct-line");
    orders.append(fig(fmtCount(a.ordersCount), a.ordersCount === 1 ? "order waiting" : "orders waiting"), fig(fmtUsd(a.moneyIn), "in if they fill"));
    const held = el("span", "ord-acct-line");
    if (a.retired) {
      const only = el("span", "ord-acct-line");
      only.append(fig(fmtUsd(a.equity), "worth now"), fig(fmtUsd(a.startedWith), "put in"), fig(fmtCount(a.positionsCount), a.positionsCount === 1 ? "position held" : "positions held"));
      figs.append(only);
      return figs;
    }
    if (a.positionsListed === false) {
      held.append(fig(fmtCount(a.fillsTotal), a.fillsTotal === 1 ? "fill so far" : "fills so far"), fig(fmtUsd(a.worth), "in contracts held"));
    } else if (a.shadow) {
      held.append(fig(fmtCount(a.fillsCount), a.fillsCount === 1 ? "simulated fill" : "simulated fills"), fig(fmtUsd(a.fillsPaid), "paid"));
      const mark = fig(fmtSignedUsd(a.fillsUpDown), "so far");
      mark.querySelector("b").classList.add(toneCls(a.fillsUpDown));
      held.append(mark);
    } else {
      held.append(
        fig(fmtCount(a.positionsCount), a.positionsCount === 1 ? "position held" : "positions held"),
        fig(fmtUsd(a.paid), "paid"),
        fig(fmtUsd(a.worth), "worth now"),
      );
    }
    figs.append(orders, held);
    return figs;
  };

  const accountTile = (a) => {
    const selected = ui.acct === a.id;
    const litTone = a.lit ? (a.halted ? " lit-bad" : a.status.dot === "good" ? " lit-good" : "") : "";
    const tile = el("button", `ord-acct${a.lit ? " ord-acct-real lit" : ""}${litTone}${a.retired ? " ord-acct-retired" : ""}${selected ? " is-selected" : ""}`);
    tile.type = "button";
    tile.dataset.acct = a.id;
    tile.setAttribute("aria-pressed", selected ? "true" : "false");
    if (a.retired) tile.dataset.explain = `The bot that traded real money before this one. It's halted. ${OLD_BOT_NOTE}`;
    const head = el("span", "ord-acct-head");
    head.append(el("span", "ord-acct-name", a.name));
    if (a.lit) head.append(badge(a.halted ? "Live halted" : a.status.word, a.halted ? "bad" : a.status.dot === "good" ? "good" : a.status.dot === "warn" ? "warn" : "neutral"));
    else if (a.retired) head.append(badge("Retired", "neutral"));
    else head.append(statusChip(a.status));
    const kind = el("span", "ord-acct-kind", a.kind);
    if (a.about) kind.append(el("span", "ord-acct-about", ` · ${a.about}`));
    tile.append(head, kind);
    if (!a.available) {
      tile.append(el("span", "ord-acct-kind", "No records available right now."));
      return tile;
    }
    if (a.lit) {
      const hero = el("span", "ord-acct-hero");
      const started = a.startedWith != null && a.startedTs ? ` Started with ${fmtUsd(a.startedWith)} on ${calendarDay(a.startedTs)}.` : "";
      hero.append(
        el("span", "ord-acct-hero-label", "Account value"),
        el("span", "ord-acct-hero-val", fmtUsd(a.equity)),
        el("span", "ord-acct-kind", `${fmtUsd(a.cash)} of it is cash.${started}${a.source === WRITTEN_DOWN ? " Last figures written down, not a live read." : ""}`),
      );
      tile.append(hero);
    }
    if (a.retired) tile.append(el("span", "ord-acct-kind", `${OLD_BOT_NOTE}${a.source === WRITTEN_DOWN ? " Last figures written down, not a live read." : ""}`));
    tile.append(tileFigures(a));
    return tile;
  };

  const renderAccounts = (accounts) => {
    const wrap = el("div", "ord-accounts");
    const realSide = el("div", "ord-real-side");
    for (const a of accounts) if (a.real) realSide.append(accountTile(a));
    const practice = el("div", "ord-practice");
    practice.append(el("div", "ord-practice-label", "Practice accounts · no real money"));
    for (const a of accounts) if (!a.real) practice.append(accountTile(a));
    wrap.append(realSide, practice);
    return wrap;
  };

  const stat = (label, value, sub, opts = {}) => {
    const box = el("div", "ord-stat");
    const lab = el("div", "ord-stat-label");
    if (opts.explain) lab.append(term(label, opts.explain));
    else lab.textContent = label;
    box.append(lab, el("div", `ord-stat-val ${opts.tone || ""}`.trim(), value));
    if (sub) box.append(el("div", `ord-stat-sub ${opts.subTone || ""}`.trim(), sub));
    return box;
  };

  const sumGroup = (title, stats) => {
    const g = el("section", "ord-sum-group");
    const grid = el("div", "ord-sum-grid");
    grid.append(...stats);
    g.append(el("h3", "ord-sum-title", title), grid);
    return g;
  };

  const ordersGroup = (a) => {
    const truncated = a.orders.length < a.ordersCount;
    const paysSub = truncated ? `For the ${fmtCount(a.orders.length)} orders listed, of ${fmtCount(a.ordersCount)}` : "If every order fills and every one wins";
    const listedAll = a.orders.length + a.closings.length;
    const countAll = a.ordersCount + a.closingCount;
    if (a.perOrderRewards === false) {
      return sumGroup("Orders waiting to fill", [
        stat("Orders waiting", fmtCount(a.ordersCount), a.closingCount ? `Plus ${counted(a.closingCount, "offer", "offers")} to sell` : null),
        stat("Money in if they all fill", fmtUsd(a.moneyIn), null, { explain: "What these orders would cost if every one filled: each order's price × its contracts, added up. Offers to sell don't count, since they put no new money in." }),
        stat("Pays if they all fill and win", fmtUsd(ordersPaysIfWin(a)), paysSub, { explain: "Each contract pays $1 if its side wins, so this is all the contracts in these orders × $1. It only happens if every order fills and every one wins." }),
        stat("Profit if they all fill and win", fmtUsd(ordersProfitIfWin(a)), "Before any fee", { explain: "What every order would gain if it filled and its side won: $1 minus the price, for each contract, added up." }),
      ]);
    }
    const rewardSub = a.rewardsFromList
      ? listedAll < countAll
        ? `From the ${fmtCount(listedAll)} orders listed, of ${fmtCount(countAll)}`
        : "From the orders waiting now"
      : "Average since it started";
    const rewardExplain = a.rewardsFromList
      ? "The bot's estimate of what its waiting orders earn per day from Kalshi's liquidity rewards, added up. What Kalshi actually pays can differ."
      : "The shadow engine's estimate of what it has earned per day from Kalshi's liquidity rewards, averaged since it started. Practice only: nothing is paid.";
    return sumGroup("Orders waiting to fill", [
      stat("Orders waiting", fmtCount(a.ordersCount), a.closingCount ? `Plus ${counted(a.closingCount, "offer", "offers")} to sell` : null),
      stat("Money in if they all fill", fmtUsd(a.moneyIn), null, { explain: "What these orders would cost if every one filled: each order's price × its contracts, added up. Offers to sell don't count, since they put no new money in." }),
      stat("Pays if they all fill and win", fmtUsd(ordersPaysIfWin(a)), paysSub, { explain: "Each contract pays $1 if its side wins, so this is all the contracts in these orders × $1. It only happens if every order fills and every one wins." }),
      stat("Rewards per day (estimate)", a.rewardsDay == null ? "Not known" : fmtUsd(a.rewardsDay), rewardSub, { explain: rewardExplain }),
    ]);
  };

  const positionsGroup = (a) => {
    if (a.positionsListed === false) {
      const paidForFills = (a.fillsPaid || 0) + (a.fillFees || 0);
      return sumGroup("Contracts held", [
        stat("Worth now", fmtUsd(a.worth), "Kalshi's own value", { explain: TEXT.kalshiWorth }),
        stat("Fills so far", fmtCount(a.fillsTotal), a.fillsTotal ? "Orders someone sold to us" : "None of its orders has filled yet"),
        stat("Paid for those fills", fmtUsd(paidForFills), a.fillFees ? `Includes ${fmtUsd(a.fillFees)} in fees` : null, { explain: "Each fill's price × its contracts, plus any fee Kalshi charged, added up." }),
      ]);
    }
    if (a.shadow) {
      return sumGroup("Simulated fills", [
        stat("Fills so far", fmtCount(a.fillsCount), "Pretend orders live prices would have filled"),
        stat("Paid for them", fmtUsd(a.fillsPaid), null, { explain: "What the filled pretend orders would have cost: price × contracts." }),
        stat("Up/down (estimate)", fmtSignedUsd(a.fillsUpDown), "Marked at today's prices", { tone: toneCls(a.fillsUpDown), explain: "What those contracts are worth at today's market prices minus what they cost. An estimate; practice only." }),
      ]);
    }
    const listed = (a.positions || []).length;
    const truncated = listed < (a.positionsCount || 0);
    const paysValue = listed || !a.positionsCount ? fmtUsd(positionsPaysIfRight(a)) : "Not known";
    const paysSub = !listed && a.positionsCount ? "The list isn't available" : truncated ? `For the ${fmtCount(listed)} listed, of ${fmtCount(a.positionsCount)}` : "If every position wins";
    return sumGroup("Positions held", [
      stat("Positions held", fmtCount(a.positionsCount), null),
      stat("Paid", fmtUsd(a.paid), null, { explain: TEXT.paid }),
      stat("Worth now", fmtUsd(a.worth), a.upDown == null ? null : `${fmtSignedUsd(a.upDown)} since bought`, { explain: TEXT.worth, subTone: toneCls(a.upDown) }),
      stat("Pays if right", paysValue, paysSub, { explain: "Each contract pays $1 if its side wins, so this is all the contracts held × $1." }),
    ]);
  };

  const detailHead = (a) => {
    const head = el("div", "section-head ord-detail-head");
    const words = el("div");
    const title = el("div", "ord-detail-title");
    title.append(el("h2", "section-title", a.lit ? "Real money account" : a.name));
    if (a.lit) title.append(badge(a.halted ? "Live halted" : a.status.word, a.halted ? "bad" : a.status.dot === "good" ? "good" : a.status.dot === "warn" ? "warn" : "neutral"));
    else if (a.retired) title.append(badge("Retired", "neutral"));
    else title.append(badge(a.badge[0], a.badge[1]));
    words.append(title);
    const writtenDown = a.source === WRITTEN_DOWN ? " These are the last figures written down, not a live read of the account." : "";
    const started = a.startedWith != null && a.startedTs ? ` Started with ${fmtUsd(a.startedWith)} on ${calendarDay(a.startedTs)}.` : "";
    const sub = a.shadow
      ? "Practice. The liquidity-rewards strategy run with pretend orders against Kalshi's live prices. No money is used, and its figures are estimates."
      : a.retired
        ? `The bot that traded real money before this one. It's halted and no longer trading. Worth ${fmtUsd(a.equity)} now, of which ${fmtUsd(a.cash)} is cash. ${OLD_BOT_NOTE}${writtenDown}`
        : a.real
          ? `${a.kind}${started} Account value ${fmtUsd(a.equity)}, of which ${fmtUsd(a.cash)} is cash.${writtenDown}`
          : `Practice: ${a.about}. Account value ${fmtUsd(a.equity)}, of which ${fmtUsd(a.cash)} is cash.`;
    words.append(el("p", "section-sub", sub));
    head.append(words);
    return head;
  };

  const panelHead = (title, sub, note) => {
    const head = el("div", "panel-head");
    const words = el("div");
    words.append(el("h2", null, title));
    if (sub) words.append(el("div", "panel-sub", sub));
    head.append(words);
    if (note) {
      const actions = el("div", "panel-actions");
      actions.append(el("span", "ord-note", note));
      head.append(actions);
    }
    return head;
  };

  const marketCell = (r) => {
    const td = el("td", "ord-c-market");
    if (r.title) td.append(el("div", "ord-q", r.title), el("div", "ord-tk", r.ticker));
    else td.append(el("div", "ord-q ord-q-ticker", r.ticker));
    return td;
  };

  const sidePill = (side) => el("span", `badge ord-side ord-side-${side === "yes" ? "yes" : "no"}`, sideWord(side));

  const table = (cols, rows, cls, meta) => {
    const wrap = el("div", "table-wrap ord-table-wrap");
    const tbl = el("table", `ord-table ${cls || ""}`.trim());
    const thead = el("thead");
    const hr = el("tr");
    for (const c of cols) {
      const th = el("th", c.num ? "num" : "");
      if (c.explain) th.append(term(c.label, c.explain));
      else th.textContent = c.label;
      hr.append(th);
    }
    thead.append(hr);
    const tbody = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      for (const c of cols) {
        if (c.market) {
          tr.append(marketCell(r));
          if (meta) {
            const line = el("td", "ord-c-meta");
            line.append(...meta(r));
            tr.append(line);
          }
          continue;
        }
        const td = el("td", `${c.num ? "num" : ""}${c.fold ? " ord-c-fold" : ""}`.trim());
        const lab = el("span", "ord-cl", c.label);
        if (c.explain) lab.dataset.explain = c.explain;
        td.append(lab);
        const out = c.cell(r);
        if (out instanceof Node) {
          td.append(out);
        } else {
          td.append(el("span", `ord-cv ${out.tone || ""}`.trim(), out.text));
          if (out.sub) td.append(el("span", "ord-cs", out.sub));
        }
        tr.append(td);
      }
      tbody.append(tr);
    }
    tbl.append(thead, tbody);
    wrap.append(tbl);
    return wrap;
  };

  const MARKET_COL = { label: "Market", market: true };

  const metaParts = (...parts) => {
    const out = [];
    for (const part of parts.filter(Boolean)) {
      if (out.length) out.push(el("span", "ord-meta-sep", "·"));
      out.push(part instanceof Node ? part : el("span", null, part));
    }
    return out;
  };

  const lapsesWords = (q) => (q.expires ? `lapses ${until(q.expires).replace(/^In /, "in ").replace(/^Closed /, "")}` : null);

  const orderMeta = (q) =>
    metaParts(
      sidePill(q.side),
      `${fmtEach(q.price)} each`,
      counted(q.contracts, "contract", "contracts"),
      q.engine ? ENGINE_WORDS[q.engine] || q.engine : null,
      `placed ${ago(q.placed)}`,
      lapsesWords(q),
    );

  const closingMeta = (q) => {
    const parts = metaParts(el("span", null, "Selling our"), sidePill(otherSide(q.side)), `${fmtEach(1 - (q.price || 0))} each`, counted(q.contracts, "contract", "contracts"), `placed ${ago(q.placed)}`);
    parts.splice(1, 1);
    parts.push(el("span", "ord-meta-note", `Kalshi order: buy ${sideWord(q.side)} at ${fmtEach(q.price)}`));
    return parts;
  };

  const positionMeta = (p) => {
    const parts = metaParts(sidePill(p.side), counted(p.contracts, "contract", "contracts"));
    if (p.closes) {
      const when = p.closes > nowSec() ? `Market closes ${until(p.closes).toLowerCase()}` : `Market closed ${ago(p.closes)}`;
      parts.push(el("span", "ord-meta-note", `${when}, ${calendarDay(p.closes)}`));
    }
    return parts;
  };

  const strategyCol = { label: "Strategy", fold: true, explain: TEXT.strategy, cell: (q) => ({ text: ENGINE_WORDS[q.engine] || q.engine || "--" }) };

  const expiresCol = { label: "Lapses", fold: true, num: true, explain: TEXT.expires, cell: (q) => ({ text: q.expires ? until(q.expires).replace(/^In /, "in ") : "--" }) };

  const orderCols = (a) => {
    const cols = [
      MARKET_COL,
      ...(a.perOrderRewards === false ? [strategyCol] : []),
      { label: "Side", fold: true, explain: TEXT.side, cell: (q) => sidePill(q.side) },
      { label: "Price", fold: true, num: true, explain: TEXT.price, cell: (q) => ({ text: `${fmtEach(q.price)} each` }) },
      { label: "Contracts", fold: true, num: true, explain: TEXT.contracts, cell: (q) => ({ text: fmtCount(q.contracts) }) },
      { label: "Money in if filled", num: true, explain: TEXT.moneyIn, cell: (q) => ({ text: fmtUsd(q.atRisk) }) },
      { label: "Pays if it fills and wins", num: true, explain: TEXT.paysIfWins, cell: (q) => ({ text: fmtUsd(q.contracts) }) },
      { label: "Profit if right", num: true, explain: TEXT.profit, cell: (q) => ({ text: fmtUsd((q.contracts || 0) * (1 - (q.price || 0))) }) },
    ];
    if (a.shadow) {
      cols.push(
        { label: "Contracts ahead of ours in line", num: true, explain: TEXT.queue, cell: (q) => ({ text: fmtCount(q.queue) }) },
        { label: "Market's reward pool per day", num: true, explain: TEXT.pool, cell: (q) => ({ text: q.pool == null ? "Not known" : fmtUsd(q.pool) }) },
      );
    } else if (a.perOrderRewards) {
      cols.push({ label: "Reward per day (estimate)", num: true, explain: TEXT.reward, cell: (q) => ({ text: q.reward == null ? "Not known" : fmtUsd(q.reward) }) });
    }
    cols.push({ label: "Placed", fold: true, num: true, cell: (q) => ({ text: ago(q.placed) }) });
    if (a.perOrderRewards === false) cols.push(expiresCol);
    return cols;
  };

  const closingCols = (a) => {
    const cols = [
      MARKET_COL,
      { label: "Selling our", fold: true, explain: TEXT.sellSide, cell: (q) => sidePill(otherSide(q.side)) },
      {
        label: "Sale price",
        fold: true,
        num: true,
        explain: TEXT.sellPrice,
        cell: (q) => ({ text: `${fmtEach(1 - (q.price || 0))} each`, sub: `Kalshi order: buy ${sideWord(q.side)} at ${fmtEach(q.price)}` }),
      },
      { label: "Contracts", fold: true, num: true, cell: (q) => ({ text: fmtCount(q.contracts) }) },
      { label: "Brings in if sold", num: true, explain: TEXT.bringsIn, cell: (q) => ({ text: fmtUsd((q.contracts || 0) * (1 - (q.price || 0))) }) },
    ];
    if (a.shadow) {
      cols.push({ label: "Market's reward pool per day", num: true, explain: TEXT.pool, cell: (q) => ({ text: q.pool == null ? "Not known" : fmtUsd(q.pool) }) });
    } else if (a.perOrderRewards) {
      cols.push({ label: "Reward per day (estimate)", num: true, explain: TEXT.reward, cell: (q) => ({ text: q.reward == null ? "Not known" : fmtUsd(q.reward) }) });
    }
    cols.push({ label: "Placed", fold: true, num: true, cell: (q) => ({ text: ago(q.placed) }) });
    if (a.perOrderRewards === false) cols.push(expiresCol);
    return cols;
  };

  const positionCols = () => [
    MARKET_COL,
    { label: "Side", fold: true, explain: TEXT.side, cell: (p) => sidePill(p.side) },
    { label: "Contracts", fold: true, num: true, cell: (p) => ({ text: fmtCount(p.contracts) }) },
    { label: "Paid", num: true, explain: TEXT.paid, cell: (p) => ({ text: fmtUsd(p.cost) }) },
    {
      label: "Worth now",
      num: true,
      explain: TEXT.worth,
      cell: (p) => (p.priced ? { text: fmtUsd(p.value) } : { text: "No price right now", tone: "ord-quiet", sub: `Counted at ${fmtUsd(p.cost)} paid` }),
    },
    { label: "Up/down", num: true, explain: TEXT.upDown, cell: (p) => (p.priced ? { text: fmtSignedUsd(p.pnl), tone: toneCls(p.pnl) } : { text: "--", tone: "ord-quiet" }) },
    { label: "Pays if right", num: true, explain: TEXT.paysIfRight, cell: (p) => ({ text: fmtUsd(p.contracts) }) },
    { label: "Market closes", fold: true, num: true, explain: TEXT.closes, cell: (p) => ({ text: until(p.closes), sub: p.closes ? calendarDay(p.closes) : null }) },
  ];

  const calm = (title, lines, figs) => {
    const box = el("div", "ord-calm");
    box.append(el("p", "ord-calm-title", title));
    for (const line of lines) if (line) box.append(el("p", "ord-calm-line", line));
    if (figs && figs.length) {
      const row = el("div", "ord-calm-figs");
      for (const [label, value, tone] of figs) {
        const f = el("div", "ord-calm-fig");
        f.append(el("span", "ord-calm-fig-label", label), el("span", `ord-calm-fig-val ${tone || ""}`.trim(), value));
        row.append(f);
      }
      box.append(row);
    }
    return box;
  };

  const noOrdersState = (a) => {
    if (a.retired) {
      return calm("No orders. This bot is retired.", [a.haltedReason ? `Its last note: ${a.haltedReason}` : null], [
        ["Cash", fmtUsd(a.cash)],
        ["Account value", fmtUsd(a.equity)],
      ]);
    }
    if (a.real) {
      return calm(
        a.halted ? "No real-money orders on this account right now. Its bot is halted." : "No real-money orders on this account right now.",
        [a.halted && a.haltedReason ? `Reason given: ${a.haltedReason}` : a.halted ? null : "The bot is trading but has nothing waiting on the board."],
        [
          ["Cash", fmtUsd(a.cash)],
          ["Account value", fmtUsd(a.equity)],
        ],
      );
    }
    if (a.halted) return calm("No orders waiting. This practice bot is paused.", [a.haltedReason ? `Reason given: ${a.haltedReason}` : null]);
    return emptyState("No orders waiting right now.");
  };

  const ordersPanel = (a) => {
    const panel = el("article", "panel ord-panel");
    const sub = a.shadow
      ? "Pretend bids the shadow engine keeps against Kalshi's live order book. No money is used."
      : a.real
        ? "Bids on Kalshi's board with real dollars. Nothing is spent until someone sells to us; then we own the contracts."
        : "Practice bids. Nothing is spent until an order fills; then the bot owns the contracts.";
    panel.append(panelHead("Orders waiting to fill", sub, showing(a.orders.length, a.ordersCount, "order")));
    if (a.pastExpiry) {
      panel.append(
        el("p", "ord-quiet-note", `${counted(a.pastExpiry, "order record is", "order records are")} left out: still marked waiting in the bot's records, but past the time Kalshi lapses them.`),
      );
    }
    if (!a.available) {
      panel.append(emptyState("This account's records aren't available right now."));
      return panel;
    }
    if (!a.ordersCount && !a.closingCount) {
      panel.append(noOrdersState(a));
      return panel;
    }
    if (a.orders.length) panel.append(table(orderCols(a), a.orders, a.shadow ? "ord-table-shadow" : "", orderMeta));
    else if (a.ordersCount) panel.append(emptyState(`${counted(a.ordersCount, "order is", "orders are")} waiting, but the dashboard doesn't get the list for this account.`));
    else panel.append(emptyState("No new orders waiting. Only offers to sell, below."));
    if (a.closingCount) {
      const head = el("div", "ord-subhead");
      const words = el("div");
      words.append(
        el("h3", "ord-subhead-title", "Offers to sell contracts we already hold"),
        el("p", "ord-subhead-sub", "These don't put new money in. If one fills, we sell what we hold at the price shown and the cash comes back."),
      );
      head.append(words);
      const note = showing(a.closings.length, a.closingCount, "offer");
      if (note) head.append(el("span", "ord-note", note));
      panel.append(head);
      if (a.closings.length) panel.append(table(closingCols(a), a.closings, "ord-table-closing", closingMeta));
      else panel.append(emptyState("The dashboard doesn't get the list of these offers for this account."));
    }
    return panel;
  };

  const positionsPanel = (a) => {
    const panel = el("article", "panel ord-panel");
    if (a.positionsListed === false) {
      panel.append(panelHead("Positions held", "Contracts the real account owns. Each pays $1 if its side wins, when the market settles."));
      const paidForFills = (a.fillsPaid || 0) + (a.fillFees || 0);
      const lines = [
        "The bot's records list each fill but not when a market settles, so the dashboard can't list positions one by one without guessing. The fills below show what was bought.",
      ];
      panel.append(
        a.fillsTotal || a.worth
          ? calm(`Kalshi values the contracts this account holds at ${fmtUsd(a.worth)}.`, lines, [
              ["Worth now", fmtUsd(a.worth)],
              ["Fills so far", fmtCount(a.fillsTotal)],
              ["Paid for fills", fmtUsd(paidForFills)],
            ])
          : calm("No contracts held yet: none of its orders has filled.", [`Kalshi values the account's contracts at ${fmtUsd(a.worth)}.`]),
      );
      return panel;
    }
    if (a.shadow) {
      panel.append(panelHead("Positions held", "The shadow engine doesn't keep a list of positions. It tracks its pretend fills instead: their totals are at the top, and the latest are below."));
      return panel;
    }
    const listed = a.positions.length;
    panel.append(
      panelHead(
        "Positions held",
        a.retired
          ? "Contracts the old real-money account still holds. Each pays $1 if its side wins, when the market settles."
          : a.real
            ? "Contracts the real account owns. Each pays $1 if its side wins, when the market settles."
            : "Contracts this practice account owns. Each pays $1 if its side wins, when the market settles.",
        listed ? showing(listed, a.positionsCount, "position") : null,
      ),
    );
    if (!a.available) {
      panel.append(emptyState("This account's records aren't available right now."));
      return panel;
    }
    if (!listed && a.positionsCount) {
      const lines = [
        `The dashboard gets only the totals for ${a.real ? "the real" : "this"} account, not the list of positions.`,
        a.real
          ? a.source === WRITTEN_DOWN
            ? "None of these totals is a live read of the account: they're the last figures written down, so they can be out of date."
            : "Worth now is read from the bot's records. The count and what was paid are figures written down earlier, so they can be out of date."
          : null,
      ];
      panel.append(
        calm(`${counted(a.positionsCount, "position", "positions")} held.`, lines, [
          ["Paid", fmtUsd(a.paid)],
          ["Worth now", fmtUsd(a.worth)],
          ["Up/down", fmtSignedUsd(a.upDown), toneCls(a.upDown)],
        ]),
      );
      return panel;
    }
    if (!listed) {
      panel.append(emptyState("No positions held right now."));
      return panel;
    }
    panel.append(table(positionCols(), a.positions, "ord-table-positions", positionMeta));
    return panel;
  };

  const fillRow = (f) => {
    const li = el("li", "ord-fill");
    const main = el("div", "ord-fill-main");
    main.append(el("div", "ord-fill-what", `Bought ${fmtCount(f.contracts)} ${sideWord(f.side)} at ${fmtEach(f.price)}`));
    if (f.title) main.append(el("div", "ord-fill-q", f.title));
    main.append(el("div", "ord-tk", f.ticker));
    const side = el("div", "ord-fill-side");
    side.append(el("div", "ord-fill-amt", `${fmtUsd(f.amount)} paid`));
    if (f.mark != null) side.append(el("div", `ord-fill-mark ${toneCls(f.mark)}`, `${fmtSignedUsd(f.mark)} so far`));
    side.append(el("div", "ord-fill-when", ago(f.ts)));
    li.append(main, side);
    return li;
  };

  const fillsPanel = (a) => {
    const panel = el("article", "panel ord-panel");
    const note = a.fillsTotal == null ? (a.fills.length ? `Latest ${fmtCount(a.fills.length)}` : null) : a.fills.length < a.fillsTotal ? `Latest ${fmtCount(a.fills.length)} of ${fmtCount(a.fillsTotal)}` : null;
    panel.append(panelHead("Recent fills", a.fillsSub, note));
    if (!a.fills.length) {
      panel.append(emptyState(a.fillsTotal === 0 ? "No fills yet." : "The dashboard doesn't get the list of fills for this account."));
      return panel;
    }
    const list = el("ul", "ord-fills");
    const shown = ui.allFills ? a.fills : a.fills.slice(0, FILLS_PREVIEW);
    for (const f of shown) list.append(fillRow(f));
    panel.append(list);
    if (a.fills.length > FILLS_PREVIEW) {
      const more = el("button", "ord-more", ui.allFills ? "Show fewer" : `Show all ${fmtCount(a.fills.length)}`);
      more.type = "button";
      more.dataset.action = "fills-toggle";
      panel.append(more);
    }
    return panel;
  };

  const renderDetail = (a) => {
    const sum = el("div", "ord-sum");
    sum.append(ordersGroup(a), positionsGroup(a));
    return [detailHead(a), sum, ordersPanel(a), positionsPanel(a), fillsPanel(a)];
  };

  const focusedHook = (host) => {
    const active = document.activeElement;
    if (!active || !host.contains(active)) return null;
    if (active.dataset.acct) return `[data-acct="${active.dataset.acct}"]`;
    if (active.dataset.action) return `[data-action="${active.dataset.action}"]`;
    return null;
  };

  const renderOrders = () => {
    const snap = state.snapshot;
    const tiles = $("ord-accounts");
    const detail = $("ord-detail");
    if (!snap || !tiles || !detail) return;
    const accounts = buildAccounts(snap);
    if (!accounts.some((a) => a.id === ui.acct)) ui.acct = (accounts.find((a) => a.lit) || accounts[0]).id;
    const selected = accounts.find((a) => a.id === ui.acct);
    const key = JSON.stringify([ui.acct, ui.allFills, Math.floor(nowSec() / 60), accounts]);
    if (key === ui.key) return;
    ui.key = key;
    const hook = focusedHook($("view-orders"));
    tiles.replaceChildren(renderAccounts(accounts));
    detail.replaceChildren(...renderDetail(selected));
    if (hook) {
      const again = $("view-orders").querySelector(hook);
      if (again) again.focus({ preventScroll: true });
    }
  };

  const wireOrders = () => {
    const host = $("view-orders");
    if (!host) return;
    host.addEventListener("click", (ev) => {
      const tile = ev.target.closest("[data-acct]");
      if (tile && host.contains(tile)) {
        if (ui.acct !== tile.dataset.acct) {
          ui.acct = tile.dataset.acct;
          ui.allFills = false;
        }
        renderOrders();
        return;
      }
      const toggle = ev.target.closest("[data-action='fills-toggle']");
      if (toggle && host.contains(toggle)) {
        ui.allFills = !ui.allFills;
        renderOrders();
      }
    });
  };

  PM.registerView("orders", { render: renderOrders, wire: wireOrders });
})();
