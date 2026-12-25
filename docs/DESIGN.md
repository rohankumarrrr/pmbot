# Design

Goal: find out cheaply whether there is a repeatable profit on Kalshi, exploit it in small size if there is, and stop if there is not.

## What changed from the first plan

The first plan had one strategy: an AI forecast blended with the market price, traded with resting limit orders. Building it surfaced four things that changed the plan.

1. **Kalshi pays for resting orders.** Its Liquidity Incentive Program pays a daily pool in about 5,800 markets (about $109,000 a day in total on 2026-11-16) to orders resting near the top of the book. Scoring live books by the program's rules shows rewards of several percent a day on the dollars at risk in many quiet markets. That is larger than any forecasting edge in the research, so reward-aware quoting became the first strategy and the forecaster became the second.
2. **The model runs through the Claude CLI.** No API keys or search subscriptions are needed, and the CLI's built-in web search replaced the planned search providers. The cost is about $0.50 of usage per event.
3. **History can be tested without hindsight problems, but only for price-based rules.** A random sample of 2.8 million Kalshi trades (2025-01 to 2026-11) measures what makers and takers actually earned. Model forecasts still need forward testing, because a model already knows how old events ended.
4. **The trade history changed two rules.** Resting bids on cheap contracts lose most of their stake when filled, so reward quotes are now ranked net of expected fill losses by price. And prices in the bot's categories were biased in 2026 (YES overpriced, favourites underpriced), so the forecast blend anchors on a corrected price, with a free price-only baseline logged for every universe market.

## The cycle

```
every cycle (default 10 min)
  catalog      pull every open event and market; store new ones; snapshot prices
               (while halted: only the markets we hold, or decided on and await a result for, by ticker)
  sync         ingest fills (simulated from the trade tape in shadow mode); record settlements
  risk         drawdown and daily-loss checks; a breach cancels everything and halts
  upkeep       cancel forecast orders whose market moved; re-quote fresh forecasts
  rewards      accrue estimated rewards; cancel quotes that stopped earning; place new ones
  leases       push forward the expiry of every order still wanted
  forecast     up to 2 events: screen -> research + rules check -> 5-model ensemble -> decide
```

All state lives in `data/ledger.sqlite`. A restart at any point is safe: orders are keyed to the decision that produced them, and the exchange is treated as the source of truth for order and fill status.

## Strategy 1: liquidity rewards

Program rules, from Kalshi's CFTC filing and help centre:

- One snapshot a second. It counts only if both sides of the book hold at least Target Size (1,000 contracts today).
- Qualifying bids on a side: walk down from the best bid, taking whole price levels, until Target Size is reached.
- Reference price: the level where cumulative size first reaches a fifth of Target Size.
- An order scores `size × discount^(ticks below the reference)`, and full weight at or above it. The discount is 0.5 today.
- Each side's scores are normalised to 1. Your snapshot score is your share on both sides. Reward = pool × your share of all scores × the fraction of snapshots that counted. Programs pay nothing under $1.
- The program is scheduled to end 2027-01-01 unless Kalshi renews it. It has been renewed before.

What the bot does with them:

- **Where to quote.** At the reference price, not the best price. It earns full weight while standing behind the orders ahead of it.
- **Which quotes.** Rank every eligible (market, side) by net yield: `(reward per day + fill_prob_day × fill_return(price)) ÷ dollars at risk`. `fill_return` is what filled resting orders returned at that price in 2026 (−45% under 15¢, −15% at 15–50¢, +5% at 50–85¢, +2% above). `fill_prob_day` is 25%, the rate the paper run measured on 2026-11-17 (0.22 a day under 15¢, 0.42 at 15–50¢, from 20 simulated fills); it started as an assumed 10%. Take the best until the capital budget or the quote limit is reached.
- **What it avoids.** Sports, crypto and mention markets; markets closing within 48 hours; markets whose price moved more than 8¢ in a day; markets trading more than 2,000 contracts a day; series that charge maker fees. These are where a resting order is most likely to be filled by someone who knows more.
- **Size.** 50 contracts a side, cut down so no quote risks more than $30. At most 60% of the bankroll in quotes and inventory, across at most 120 quotes.
- **Inventory.** A filled side is held to settlement and not re-quoted while the position is full. The other side keeps quoting; if it fills too, the pair locks in the spread.
- **Staying put.** A program pays only if the account's share reaches $1 by the end of its period (1 to 7 days), so rewards are counted per program. A quote is placed only where what is already earned plus what it would add clears $1.50 by the end; new quotes go first to programs already earning; and a quote that can no longer reach $1 is pulled. The first live day spread an estimated $8.85 over 141 markets and none reached the floor.
- **Too close to the answer.** "Closing within 48 hours" is judged by when the outcome is decided (the earlier of the close and the expected expiration), and "price moving" falls back to the previous day's book when nothing traded then. Both gaps cost money live.
- **Refusals.** If the exchange refuses an order because the book moved while it was being placed, that market is not quoted again for 6 hours.
- **Upkeep.** A quote is cancelled when the reference price moves two ticks away (one tick caused constant re-quoting on paper: 79% of cancels, and the hourly order cap was reached), the side drops below Target Size, the market stops being eligible, the price would cross, or its reward no longer covers its expected fill cost. Each cancel is kept with its reason and the numbers behind it (`lp_cancels`). A quote pulled only to follow its price is placed again at the new reference in the same cycle; when it is not, the cycle's log line says why (`lp_moved_not_requoted`): it no longer qualifies there, the room it freed went to another market, or another rule stopped it. Over two days on the $100 paper copy, 24 of 79 such pulls ended with the room given to another market, and the cents earned in the market left behind counted for nothing. A moved quote therefore has first claim on the room it freed, ahead of any other market, however much that one has at stake.

In shadow mode the reward is an estimate: each cycle the bot scores the live book with its order added, and credits that share of the pool for the time since the last cycle. Fills are simulated from the trade tape with queue position. Only a live test can confirm what Kalshi actually credits.

### Families, and settings changed while running

- **Family cap.** Markets are grouped by the first 8 letters of their series name (`lp.family_prefix_len`), a crude stand-in for "moves on the same news". At most `lp.max_markets_per_family` (3) are quoted or held per family. On 2026-11-20 the live bot was filled in 17 gas-price markets, one per state, on one piece of news.
- **Pause.** `lp.exclude_families` lists ticker prefixes that are not quoted; quotes already resting there are pulled (`family_paused`).
- **Run-time settings** (`overrides.py`). `pmbot set`, `unset`, `pause` and `unpause` store changes to `lp.*` in the bot's ledger; the reward strategy re-reads them at the top of every step. Each change is logged as a `setting_changed` risk event. Hard limits and anything outside `lp` are refused. The intended use is a quick experiment, usually on the twin, that is then either promoted into the config file or unset.

### Offering out filled positions

A filled quote leaves a position that ties up budget until its market settles, which can be months. With `lp.offer_out_positions` on, the bot rests an offer on each position: a bid on the other side for exactly the contracts held, at that side's reference price. A YES and a NO contract in one market pair off into $1, so buying NO at 94c against YES held is selling the YES at 6c. The offer earns the program's reward like any quote. A fill closes the position at the going price and frees the budget.

Such an order (decision kind `lp_close`) puts nothing new at risk, so the per-quote cap, the budget, the payout floor and the yield rule do not apply to it, and it does not count as dollars at risk. It is cancelled the moment it is larger than the position it closes (`position_gone`), so it can never open a position on the other side.

The setting is off by default on legacy live configs and verified on Kalshi's demo exchange as of 2026-12-04: 820 `lp_close` orders accepted with zero `insufficient_balance` rejections even when combined resting buy notional exceeded total cash balance, confirming Kalshi nets closing offers against held opposing positions at zero incremental cash margin.

## Binary SBE Event Engine & Multi-Engine Shadow Lab

Kalshi's `kalshi.predictions.sbe.v1` WebSocket protocol replaces 300-second REST polling with sub-second binary market data across `external-api-ws`, `user-ws`, and `external-feeds`:

- **Codec & Book (`kalshi/sbe.py`, `orderbook.py`, `kalshi/ws.py`):** Decodes all 24 SBE v1 templates (`1–9`, `16–27`, `32–34`), maintains integer-scaled (centicent / centicontract) L2 books with zero float drift and exchange-clock / `sid`-sequence gap resync via `get_snapshot`.
- **5-Layer Toxic-Flow Shield (`sbe_shield.py`):** Sub-second protection for LIP quoting — (1) queue-drain cancel when depth ahead drops >60%, (2) sweep-print cancel on aggressive trades hitting within 1 tick, (3) cross-family contagion pull across sibling series tickers with a 60s cooldown, (4) immediate LIP `ref`/zero-share re-anchoring and exact-second `RealtimeAccrualTracker` integration, and (5) instant fill-to-closing-offer triggers.
- **Async V2 Executor (`kalshi/async_exec.py`):** Persistent `httpx.AsyncClient` supporting single/batch creates, V2 batch cancels, price-omitted lease amends (preserving queue priority), Advanced-tier write token bucket, and hourly order guardrails (which never block cancels or lease amends).
- **Three Quantitative Pricing Engines (`engines/`):**
  - `rfq_pricer.py`: Cross-category Combo / Parlay RFQ maker with strict distinct-event, distinct-game, distinct-15-minute-settlement-window (`same_window_correlation` across `15M` series), and distinct-settlement-hour crypto (`same_hour_crypto_correlation` via `extract_crypto_hour_key` on `Crypto`-category legs) correlation filtering, exact Poisson-binomial `allowed_leg_misses` DP, `$0.75` dual-bid validation, maker-fee-adjusted bid bounds, real top-of-book leg depth enforcement (`min_leg_depth` without synthetic floors or missing-size defaults), a rolling 10-minute trailing-median `leg_book_emptied` guard (`check_leg_book_emptied`, rejecting when depth falls below 25% of the median across `>= 3` earlier snapshots, such as during live NFL replay reviews), and a per-game Sports exposure cap (`max_bankroll_pct_per_game = 0.10`, `$50` of `$500` bankroll, refusing with `game_exposure_cap` whenever open quotes plus held won exposure on any Sports game key from `extract_sports_game_key` plus the candidate quote's worst-side max loss with maker fee would exceed the cap; tracked by the typed `GameExposureTracker` in `sbe_shadow.py` and `sbe_demo.py`, releasing unfilled closes and settled games).
  - `crypto_pricer.py`: Student-t digital option pricer and exact discrete Brownian-bridge final-60s TWAP variance-collapse model driven by `cfbenchmarks_value_5hz`, with analytical delta-cancel thresholds.
  - `weather_anchor.py`: 24-station NWS/ASOS METAR `RMK` (Local Standard Time) ground-truth engine flagging mathematically `dead`/`locked` `KXHIGH*` brackets, stale quotes, and per-event `ladder_gap` (the max `|fair_prob - mid|` across two-sided brackets in the event, `0.0` when none exist; logged in `sbe_weather_signals.ladder_gap` on shadow without changing `recommended_side`, enforced at `weather_max_ladder_disagreement = 0.12` on demo to skip the entire event when any bracket disagrees with the market by more than 12¢, and explicitly disabled on live via `weather_max_ladder_disagreement = None`).
- **Shadow Harness & Tape Recorder (`sbe_shadow.py`, `recorder.py`):** Runs all four engines concurrently in read-only shadow mode (`pmbot sbe-shadow`) against live production SBE streams, logging every shield cancel alongside a 300-second unshielded counterfactual ghost order to directly measure avoided adverse selection, while rotating gzipped tape under a strict disk quota. Engine 2 shadow leg-quote fetching resolves series categories via `/series`, enforces a 15-second freshness TTL for Sports legs (120 seconds for non-Sports) behind coalesced, paced `/markets` batching (`<= 4 req/s` ceiling so shadow cannot crowd live), maintains a bounded 10-minute per-leg depth history, tracks live open and unsettled won Sports per-game exposure in `GameExposureTracker` (hydrating recent `would_win = 1` shadow wins on restart and releasing games when unfilled outcomes resolve or markets settle), writes each leg's `bid`, `ask`, `depth`, `trailing_median`, `snapshot_age_s`, and Sports `game_key` / `game_exposure_usd` into `sbe_rfq_signals.legs_json`, and checks each quoteable request after deletion (or 120s timeout, plus a 5s delay) against Kalshi's public `/markets/trades` (paced `<= 1 req/s` with `429` backoff) via `match_rfq_trades()`, storing winning-maker VWAP, `would_win`, gap, and both margins vs `p_mid` in `sbe_rfq_outcomes`.
- **Live Read-Only Quant Terminal (`web/`, `pmbot dashboard-server`):** Serves a multi-view dark TradingView Lightweight Charts web app over HTTP and Server-Sent Events (`/api/stream`), opening every SQLite database strictly in read-only mode (`?mode=ro`, `PRAGMA query_only=ON`, short busy timeout) so observability never locks or writes to any live bot ledger. Three tables of the shadow database (`sbe_lp_accruals`, `sbe_rfq_signals`, `sbe_weather_signals`) are treated as insert-only: the server keeps running totals over them in memory (`web/shadow_totals.py`) and each refresh reads only the rows added since the last one. It counts from the start again when the file is replaced, when its first or newest counted row is gone, or when a read fails half-way; after editing or deleting other old rows by hand, restart the dashboard server. The totals reproduce SQLite's own results exactly, including its compensated `SUM()` (3.43 and later) and its order for equal values. The 2-second pulse only does work for what changed: heartbeats are read again when a new row arrives (and come back as one row, because `sqlite3` gives up Python's global lock on every row and a running full refresh is slow to hand it back), the newest tape files are unzipped onward from where the last pulse stopped, the tape folder is listed again only when its modification time changes, and one `systemctl show` covers all units. Its eight tabs (Overview, Orders, Liquidity rewards, Crypto bets, Weather bets, Quote requests, Bots, Tests & research) are written in plain English for a reader who doesn't trade: each opens with what that strategy does and whether it uses real money, labels figures by what they mean for the account, keeps estimates and practice runs labelled as such, and explains remaining jargon in a tooltip. Orders lists every account's waiting orders, closing offers, positions and fills with the money in each and what it pays if it wins. The real-money account it leads with is the `sbe-live` runner's (`data/sbe_live.sqlite`, `fleet.sbe_live` in the snapshot), alongside manually verified main-account rewards read from the untracked `data/sbe_live_credits.json` record when present and valid; the older remote `live` bot is shown as retired. The front end is plain scripts and stylesheets with no build step: `static/js/core.js` (shared helpers, chart theme, view registry), one `static/js/views/<tab>.js` and `static/css/views/<tab>.css` per tab, and `static/js/main.js` (top bar, tabs, stream). On a phone the sticky top bar shrinks to one row (the real-money state and the connection dot) over the tab strip, which keeps the open tab in view; the practice bots, coin prices and data-feed figure move to a row that scrolls away, every control has a 44px tap target, and tooltips open and close by tap. It installs to a phone's Home Screen as a standalone app (`static/manifest.webmanifest`, icons in `static/icons/`, safe-area padding for the status bar and notch) with no service worker, so it never shows cached figures; when it comes back to the foreground or its stream goes quiet it refetches the snapshot and reconnects. The server opens its port before it collects anything: until the first snapshot is ready `/api/health` says `starting`, `/api/snapshot` answers 503 and the stream sends `starting` events, so the page shows a starting note (with the error if a read failed) instead of empty figures. Static single-account snapshots (`pmbot dashboard`, `scripts/dashboard.sh`) remain available alongside the live server.

## Strategy 2: forecast blend

- **Universe.** Non-sports events priced 15–85¢, spread ≤ 4¢, at least 20 contracts on both sides, closing in 2–60 days. Newer listings first. Politics, elections and financials are forecast and scored but not traded until they prove out.
- **Screen** (Haiku, no web): is this forecastable from public information, and are the rules clear? About 15% of slots skip the screen at random so the screen itself can be evaluated.
- **Research** (Sonnet, web search): a dated fact dossier, a base rate, upcoming events, and a rules check that asks whether the outcome has already been decided. If it has, or the rules are unclear, the event is skipped.
- **Ensemble.** Opus ×2, Sonnet ×2, Haiku ×1 read the same dossier and never see the market price. The median is the model probability; the spread across samples is the uncertainty.
- **Anchor.** The market mid is first corrected for how such prices resolved in 2026: `anchor = sigmoid(a + b·logit(mid))` with `a = −0.05, b = 1.10`.
- **Blend.** `p_final = sigmoid(w·logit(anchor) + (1−w)·logit(p_model))` with `w = 0.67` until refitted on resolved forecasts. Model calibration is the identity until then too.
- **Baseline.** Every universe market gets a price-only prediction (the anchor) logged once a week. It costs nothing, resolves by the hundred, and is the benchmark the model has to beat.
- **Budget.** Up to 12 forecasts in any 24 hours, paced at 2 per 4 hours so they are spread across the day, and one event per series per day. Events the screen or rules check rejects do not use a slot; a daily dollar cap covers everything.
- **Order.** Post-only, one tick inside the spread when there is room, otherwise joining the best price. Sized at 0.2× Kelly, capped at 3% of bankroll per market and 10% per event. Needs at least 3¢ of edge after fees, and more than the ensemble's own disagreement.
- **Staleness.** Prices are re-read after research. An order is pulled if the mid moves more than 3¢ from the decision.

The model never has tools that can place orders. Web content is untrusted, and its only outlet is one probability among five.

## Risk

- Per-market cap 3% of bankroll, per-event cap 10%, counting filled positions plus the unfilled part of resting orders.
- Halt and cancel everything at a 20% drawdown from peak equity or a 5% loss in a day. A halt is cleared only by hand, and trading restarts with the next full cycle. On an exchange, `pmbot halt` reads nothing first: it sets the halt flag, sends the account-wide cancel-all and triggers the order group side by side, repeats each until it is confirmed or five minutes are up, and says "halted" only when all are. An order is recorded before the flag is checked one last time and it is sent, so a halt either stops it or knows to wait for it.
- An SBE runner that halts or stops records an order as cancelled only once the exchange confirms it. It tries the others again: a stop every second for up to 30 seconds, a halt at every reconcile. What a stop can't confirm stays recorded as resting and is logged as `stop_unconfirmed`. "Not found" is no proof for an order sent in the last 15 seconds that the exchange never answered.
- Order writes are never retried automatically. Every order carries a client ID derived from its decision, so a replay cannot double-submit.
- On the exchange, all orders sit in one order group with a rolling contract limit, and are cancelled if trading pauses. A halt sends the account-wide cancel-all and triggers the group, and a failure of the first does not stop the second: Kalshi refuses a second cancel-all within a minute. The bot triggers the group only while the halt flag is set, and looks at the flag again afterwards: if `pmbot resume` was typed while the trigger was on its way, it resets the group, because a triggered group would have every later order refused. It never clears the flag itself.
- The SBE runners' halt deletes their order groups. After `pmbot sbe-live-resume`, a runner that is still running first gets the halt's cancels confirmed, then creates new ones at its next reconcile, and sends nothing until they exist. `sbe-live` started while halted only watches: its heartbeat says `restart_to_trade` after a resume, and it places nothing until it is restarted; the resume command says which of the two it is. The command also says that a drawdown or daily-loss halt returns at the next check while equity is below the floor. On `sbe-live` an order whose exchange shard has no group of its own is never sent; a group that couldn't be created is tried again at every reconcile.
- **Order leases.** Every order is placed to expire 15 to 20 minutes out (`risk.order_lease_minutes`), and each cycle pushes the expiry of the orders it keeps forward, in place, without losing queue position. If the bot, its server or its network stops, the orders lapse on the exchange within one lease. Before this, a stopped bot left reward quotes resting for up to 7 days; on paper, one order was filled 11¢ through the market while the machine slept. Verified on the demo exchange by stopping the bot and watching its orders disappear.
- Positions are valued at the midpoint of the latest book no wider than 10¢, or at cost if there has never been one. A wide book's midpoint is not a price.
- On an exchange, equity is measured from the cash the account began with, so a restart cannot shift it.
- A YES and a NO held in one market pair off into $1, and the exchange pays it at the fill. Fills are paired in the order they happened: the gain or loss on each pair is realised then, and the contracts still held are carried at the average price paid for them, so a position's cost is never negative and a later fill cannot change what an earlier pair made. Folding the pairs' gain into the leftover's cost made 10 contracts "cost" −$107 on the demo exchange, which cut the bankroll taken at the next start by that much and read as $107 of extra room under that market's cap.
- For live trading: a dedicated subaccount holding only the test bankroll, and an API key that can only read and trade inside it (no transfers, no key management). `scripts/setup_subaccount.py` sets both up and can delete the key it was given for the whole account.

## Gates

`config/gates.yaml` holds the thresholds, written before any forecast resolved. In short:

| Gate | Question | Evidence |
|---|---|---|
| 0 | Does the forecast add anything to the price? | 350 resolved events; blended Brier beats the market's on the later half with a 95% interval below zero; simulated profit positive even without the best event |
| 1 | Is execution sound? | Demo exchange: no duplicate or orphaned orders across forced restarts; kill switch verified; ledger matches exchange fills |
| 2 | Does it work with real money? | $250–1,000, 100+ fills over 50+ events; profit after fees ≥ 0; halt at −20% |
| 3 | Scale? | At most 2× a quarter while gate 2 holds |

The reward strategy has its own, shorter path: a few days of shadow estimates, then a small live test, because credited rewards are observable within days and the program has an end date.
