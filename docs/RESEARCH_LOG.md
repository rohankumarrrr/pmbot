# Daily Outside Research & Alpha Intelligence Log

Standing routine established **2026-12-08** on Rohan's instruction: during every Morning Daily Review (`08:00–11:00 CST`), run a targeted outside research sweep to catch new exchange capabilities, rule changes, academic microstructure insights, and practitioner alpha before competitors do, and feed concrete hypotheses into our models, shields, and execution stack.

## Daily 4-Pillar Research Rubric

1. **Kalshi API, Changelog & Exchange Mechanics:** New endpoints, SBE/WebSocket/FIX additions, batch/cancel/amend behavior, subaccount permissions, fee schedule adjustments, LIP/DLP/CLIFF incentive rules, and new market/product formats. Always verify live endpoints or schemas before relying on secondary summaries.
2. **Prediction Market Ecosystem & Cross-Venue Shifts:** Structural moves across Kalshi, Polymarket, ForecastEx/IBKR, CME, and regulated retail venues; CFTC rule filings; cross-venue pricing/settlement mechanics.
3. **Academic & Quantitative Microstructure Literature:** New working papers (arXiv, NBER, SSRN, Stanford/Chicago/finance journals) on binary-option market making, adverse selection, VPIN/order-flow toxicity, favorite-longshot bias, volatility risk premiums, RFQ quoting, and queue dynamics.
4. **Practitioner & Community Signal:** Builder writeups, open-source tools, blogs, Substacks, and trader discussions (`r/algotrading`, `r/Kalshi`, GitHub, quant posts) highlighting what is working, failing, or shifting in live prediction markets.

### Conversion Rule (Research → Alpha)
Every logged item must state **(a) Source**, **(b) Verified Finding**, **(c) Concrete Hypothesis / Model Change**, and **(d) Status** (`queued`, `testing-tape`, `testing-demo`, `promoted`, `rejected`). Never copy hype uncritically; test every idea on our recorded SBE tape or Demo before touching live capital.

---

## 2026-12-08 — Day 1 Sweep (Baseline + Immediate High-Signal Alpha)

### 1. Kalshi API & Exchange Mechanics
- **Single-Subaccount Keys Now Support `batch-create` & `batch-cancel` (Nov–Dec 2026 Changelog):**
  - *Finding:* Kalshi relaxed subaccount API key restrictions so keys locked to a single subaccount can execute `batch-create` and `batch-cancel` directly, with the backend inferring the subaccount context.
  - *Impact on `pmbot`:* Our `AsyncKalshiExecutor` (`src/pmbot/kalshi/async_exec.py`) already implements `batch_create_orders` and `batch_cancel_orders`. For the **SBE Demo Execution Gate** and future locked-subaccount live launch, we can fire **single-RTT `batch_cancel_orders`** on `family_contagion` and crypto `delta_cancel` waves instead of serial cancels (`1 × RTT` vs `N × RTT`).
  - *Status:* `testing-demo` (wired into `pmbot-sbe-demo` cancel coalescing worker in `src/pmbot/sbe_demo.py`).
- **Pyth SBE External Feed (Template 34) Available Alongside CF Benchmarks:**
  - *Finding:* Kalshi's `kalshi.predictions.sbe.v1` external feeds include both **CF Benchmarks** and **Pyth**. Our codec (`src/pmbot/kalshi/sbe.py`) already decodes template `34` (`_decode_pyth_value`), yet `sbe_shadow.py` does not currently subscribe to or consume Pyth ticks.
  - *Impact on `pmbot`:* Probe active Pyth channels on the SBE feeds socket to see whether Pyth leads/cross-validates CF Benchmarks for Engine 3 (BTC/ETH/SOL) or unlocks non-crypto underlying feeds (equities/FX/commodities) at millisecond latency.
  - *Status:* `queued` (probe Pyth SBE symbols in shadow).
- **Incentive Restructuring (VIP Terminated Oct 13, 2026; LIP + DLP + 25% CLIFF Combos Survive):**
  - *Finding:* Kalshi self-certified termination of the Volume Incentive Program (VIP) effective Oct 13, 2026, concentrating ongoing rewards in (i) resting-order **Liquidity Incentive Program (LIP)** snapshots (running through early 2027), (ii) institutional **Designated Liquidity Provider (DLP)** programs, and (iii) **Sports Prop Combo CLIFF** (25% of multi-leg combo fees rebated to component-leg makers). Note: changelog mentions a `GET /dlp_programs` listing endpoint, though `GET /trade-api/v2/dlp_programs` returned `404` on 2026-12-08 — verify the exact public path before integrating.
  - *Impact on `pmbot`:* Confirms resting-order LIP (Engine 1) is structurally aligned with Kalshi's post-VIP incentive direction. If DLP-covered series can be queried cleanly, filtering out DLP-dominated series could raise Engine 1's effective pool share per dollar posted.
  - *Status:* `queued` (verify DLP endpoint path / inspect `/incentive_programs` fields).
- **Execution Safety & Protocol Expansion (`CancelOrderOnPause`, FIX/SBE CoD, Margin/Perpetuals):**
  - *Finding:* Kalshi supports `CancelOrderOnPause` (`21006` in FIX), Cancel-on-Disconnect (CoD) on institutional sessions, private SBE `fills`/`orders`/`positions` streams (already decoded in `sbe.py` templates `6–9`), and a separate Margin/Perpetuals SBE protocol (`kalshi.margin.sbe.v1`).
  - *Impact on `pmbot`:* Subscribe to private SBE `fills`/`orders` in the SBE Demo Execution Gate so fill/cancel reconciliation happens in milliseconds rather than waiting for REST polls (eliminating cancel-vs-fill races). Keep Margin/Perpetuals on the radar for later phases.
  - *Status:* `testing-demo` (live-verified exact SBE private channels `fill`, `user_orders`, `market_positions`, `order_group_updates` on `external-api-ws`; wired into `pmbot-sbe-demo` with 60s REST parity audit).

### 2. Academic & Quantitative Microstructure Literature
- **Bartlett & O'Hara (Stanford / NBER, Apr 2026) — *"Adverse Selection in Prediction Markets: Evidence from Kalshi"* (41.6M trades):**
  - *Finding:* Single-name event contracts suffer much higher informed price impact (Kyle's $\lambda$, Glosten-Harris) than broad macro markets, yet makers earn ~2× more per contract because retail bettors systematically overbet **YES** on contracts that mostly settle **NO** (an **"optimism tax"** generating ~1.52× behavioral surplus over informed adverse-selection losses). Crucially, an adapted **VPIN (Volume-Synchronized Probability of Toxicity)** computed on Kalshi's signed `taker_side` trade flow reliably predicts market-maker losses specifically in single-name contracts.
  - *Impact on `pmbot` (TWO high-leverage Engine 1 experiments):*
    1. **Real-Time SBE Signed-Flow VPIN Shield:** We already stream every SBE `trade` frame with exact `taker_side` (`yes`/`no`). Compute rolling volume-bucketed VPIN per ticker and add a VPIN toxicity pull trigger to Engine 1; backtest on our 114h+ recorded SBE tape (`data/tape/`) to measure avoided adverse fills vs lost LIP accrual.
    2. **Asymmetric "Optimism Tax" NO Skew:** Test leaning quotes asymmetrically toward **NO** (wider buffer / higher hurdle on YES bids vs NO bids) on single-name LIP contracts where retail YES overbetting dominates.
  - *Status:* `queued` (offline replay test on recorded 114h+ SBE tape first).
- **Feil & Nendel (arXiv, Jul 2026) — *"Optimal Market Making in Prediction Markets"*:**
  - *Finding:* Because binary contracts jump to `0` or `1` at settlement, standard linear Avellaneda-Stoikov inventory penalties misprice tail risk; optimal HJB bid-ask quotes derive reservation skew in **latent-belief / logit space** (`logit(p)`), where inventory price adjustment scales naturally with `p(1-p)` and compresses near the `0` and `1` boundaries.
  - *Impact on `pmbot`:* Replace/augment linear inventory skew in Engine 1 closing offers and Engine 3 quoting with logit-space reservation pricing `sigmoid(logit(mid) - gamma * q)` so tail quotes stay competitive while mid-probability inventory risk is aggressively shaded.
  - *Status:* `queued` (replay + unit-test against Engine 1/3 fills).
- **Bürgi, Deng & Whelan (updated 2025/2026) — *"Makers or Takers: The Economics of the Kalshi Prediction Market"* & Polymarket CLOB Anatomy (arXiv, 2026):**
  - *Finding:* Confirms pervasive favorite-longshot bias on Kalshi (cheap contracts yield as low as 43¢ per dollar, transferring surplus to passive makers) and warns that naive trade-sign classifiers (Lee-Ready) get only ~59% accuracy on prediction-market CLOBs — validating our reliance on Kalshi's native signed SBE `taker_side` field rather than inferred trade direction.
  - *Status:* `validated` (confirms our `min_bid_price >= 0.15` floor and Engine 4 `favorite_maker` thesis).

### 3. Practitioner & Community Signal
- **Multi-Member Weather Ensemble Pricing (NOAA GEFS / AIGEFS / ECMWF via AWS Open Data & Open-Meteo):**
  - *Finding:* Quantitative weather traders on Kalshi consistently outperform point NWS forecasts by ingesting **31–62 member raw numerical weather ensembles** (GEFS / AIGEFS / ECMWF) to construct full daily-high temperature probability distributions across brackets (`Bxx.5`, `Txx`) hours before ASOS readings lock in.
  - *Impact on `pmbot` (Engine 4 Upgrade):* Right now Engine 4 uses point NWS forecasts + ASOS hard bounds (`432/432` late-day `favorite_maker` at `+2.29%` ROI). Adding free 31-member NOAA GEFS / Open-Meteo ensemble distributions gives Engine 4 an **intraday probability model** with genuine forecast dispersion (`sigma(city, horizon)`) instead of a fixed assumed error band.
  - *Status:* `queued` (shadow-score GEFS/Open-Meteo ensemble probs alongside current NWS point model in Engine 4).
- **Short-Duration Crypto Lessons (`r/algotrading`, `r/Kalshi`):**
  - *Finding:* Community post-mortems report that directional momentum, whale chasing, and buying crashing favorites bleed out on short-duration crypto markets once Kalshi's `0.07 * C * P * (1-P)` taker fee and adverse selection hit; the surviving edge is **0%-fee passive maker quoting with fast adverse-flow protection**.
  - *Impact on `pmbot`:* Directly corroborates Engine 3's live shadow design (0% maker fee + 5 Hz CF Benchmarks delta-cancel shield: `+12.6%` shielded vs `+6.1%` unshielded across 84 hourly events).
  - *Status:* `validated`.

---

## 2026-12-09 — Day 2 Sweep (Execution Safety Gaps, CFTC Rule 40.11, RFQ Winner's Curse & Weather Ensembles)

### 1. Kalshi API & Execution Mechanics
- **Concrete Codebase Gap Caught — `cancel_order_on_pause` & Server-Side `order_groups` Missing in `async_exec.py`:**
  - *Finding:* Kalshi's `order_groups` enforce a server-side rolling 15-second contract fill limit that instantly cancels all group orders if tripped, and `cancel_order_on_pause: true` automatically pulls orders on unexpected market halts or Thursday 03:00–05:00 ET maintenance. Also confirmed `amend_order` preserves queue priority **only** when amending expiry or decreasing size (price changes or size increases lose queue position). Auditing our repo showed `src/pmbot/kalshi/client.py` sets `cancel_order_on_pause: True` and supports `order_group_id`, whereas `src/pmbot/kalshi/async_exec.py` has **neither** wired yet.
  - *Impact on `pmbot`:* Add `cancel_order_on_pause=True` and `order_group_id` support to `OrderRequest` / `AsyncKalshiExecutor` (plus an engine-level 15s contract cap group) **before** launching the SBE Demo Execution Gate; always use expiry-only amends for lease extension to preserve queue priority.
  - *Status:* `queued` (prerequisite for SBE Demo Execution Gate).
- **Pyth SBE Asset Scope Clarified (`docs.kalshi.com`):**
  - *Finding:* Kalshi's Pyth WebSocket feed streams real-time spot metals, commodities, FX pairs, Treasury yields, and crypto indices (requires an active Pyth feed subscription on authenticated WS).
  - *Impact on `pmbot`:* Worth testing in shadow whether our read-only key receives Pyth template `34` ticks for Treasury/FX/metals markets.
  - *Status:* `queued`.

### 2. Prediction Market Ecosystem & Regulatory Shifts
- **CFTC Final Rule (Reg 40.11 + Appendix F, Dec 4, 2026) & Insider-Trading Enforcement Pressure:**
  - *Finding:* On Dec 4, 2026, the CFTC finalized its "public interest" / gaming review rule (90-day scrutiny timeline for war/terrorism/assassination/unlawful contracts) amid Congressional pressure following political and military insider-trading scandals (speech-content and foreign-leader markets). Traditional brokerages (IBKR/ForecastEx, CME/FanDuel Predicts, Robinhood) continue expanding regulated event-contract distribution.
  - *Impact on `pmbot`:* Reinforces keeping `cancel_order_on_pause=True` on all orders and favoring objective, externally-anchored categories (**Crypto CF Benchmarks**, **Weather NWS ASOS**, **Macro**) over political/single-official insider-prone contracts in Engine 1 LIP quoting.
  - *Status:* `queued` (incorporate category/insider-risk filter & `cancel_order_on_pause` into Engine 1).

### 3. Academic & Quantitative Microstructure Literature
- **Barzykin, Bergault, Guéant & Lemmel (arXiv / *Risk* Cutting Edge, 2025–2026) — *"Optimal Quoting under Adverse Selection and Price Reading"* & Hendershott et al. (*Journal of Finance*, 2026) — *"Quote Competition in Corporate Bonds"*:**
  - *Finding:* Multi-dealer RFQ quoting faces two compounding hazards: (a) **winner's curse** (winning an $N$-dealer common-value auction implies having the most aggressive / mispriced quote), and (b) **skew sniffing** (counterparties read dealer quote skews to infer inventory).
  - *Impact on `pmbot` (Engine 2 RFQ):* In the SBE Demo Execution Gate, shade Engine 2 quotes wider than naive leg-sum fair value as a function of leg count and book liquidity, avoid leaking small-account inventory via predictable skew, and evaluate Engine 2 strictly on **post-fill markout conditional on acceptance** rather than raw hit rate.
  - *Status:* `queued` (Engine 2 Demo Gate design).

### 4. Practitioner & Community Signal (Live-Verified!)
- **Calibrated Weather Ensemble Pipeline (`ensemble-api.open-meteo.com` — Live-Verified 51 ECMWF IFS Members):**
  - *Finding:* Verified `https://ensemble-api.open-meteo.com/v1/ensemble` returns **51 live `ecmwf_ifs025` daily-max members** with zero authentication (`<1s`). Practitioner post-mortems warn raw global ensembles suffer severe local microclimate bias (e.g., `+5°F` to `+7°F` warm bias at coastal stations like KLAX) and under-dispersion; profitable pipelines apply **(i) 30–60d rolling per-station bias correction against NWS CLI truth**, **(ii) inverse-MAE weighting across ECMWF + GEFS + NWS NBM**, **(iii) Student-t / KDE integration over Kalshi strike brackets**, and **(iv) multi-model consensus gating on 1–3 day horizons** (letting ASOS hard bounds handle same-day tails).
  - *Impact on `pmbot` (Engine 4):* Log daily `ecmwf_ifs025` 51-member ensemble forecasts alongside our existing NWS/ASOS tracker (`504/504` late-day `favorite_maker`) to build a rolling per-station bias & MAE table for calibrated 1–3 day intraday bracket pricing.
  - *Status:* `implemented` (`fetch_open_meteo_ensembles` + `ensemble_bracket_prob` in `src/pmbot/engines/weather_anchor.py`; hourly 17-station 51-member logging wired to `sbe_weather_ensembles` in `src/pmbot/sbe_shadow.py`).

---

## 2026-12-10 — Day 3 Sweep (Live 0% Maker Fee Verification, Execution Audit Correction, Crypto Jump/Pin Risk & Combinatorial Simplex Bounds)

### 1. Kalshi API & Execution Mechanics (Live-Verified!)
- **Live Series Fee Audit Contradicts Secondary Web Claims — All 13 Audited Crypto & Weather Series Are `0%` Maker Fee Today:**
  - *Source:* Live queries against `GET /trade-api/v2/series/{series}` and `GET /trade-api/v2/series/fee_changes?show_historical=false` on 2026-12-10.
  - *Verified Finding:* Several third-party guides and search summaries claim Kalshi's hourly/15-min crypto series already charge `quadratic_with_maker_fees` (`0.0175 * C * P * (1-P)`). Direct live API inspection proved those secondary claims **false today**: all **13 audited series** (`KXBTC`, `KXBTCD`, `KXBTC15M`, `KXETH`, `KXETHD`, `KXETH15M`, `KXSOL`, `KXSOLD`, `KXSOL15M`, `KXHIGHNY`, `KXHIGHCHI`, `KXHIGHMIA`, `KXHIGHAUS`) return `fee_type: "quadratic"`, `fee_multiplier: 1` (**0% resting maker fee**), and `GET /trade-api/v2/series/fee_changes?show_historical=false` returns **0 upcoming fee changes**.
  - *Concrete Hypothesis / Model Change:* Confirms Engine 3 (Crypto VRP) and Engine 4 (Weather) `0%` maker-fee assumptions are 100% live-accurate today. Add a lightweight startup + daily monitor on `GET /trade-api/v2/series/fee_changes` so our engines automatically detect and alert/reprice if Kalshi ever schedules a migration to `quadratic_with_maker_fees` before quoting live.
  - *Status:* `implemented` (`AsyncKalshiExecutor.get_series`, `get_series_fee_changes`, `check_maker_fee_guard`, and fail-closed `is_zero_maker_fee` in `src/pmbot/kalshi/async_exec.py`; unit-tested + live-verified `0` violations across 10 crypto/weather series).
- **Kalshi V2 Order Safety Audit (`async_exec.py` Verification & Day 2 Correction):**
  - *Source:* Kalshi V2 `/portfolio/events/orders` docs + direct inspection of `src/pmbot/kalshi/async_exec.py` (`OrderRequest` lines 39–120, `AsyncKalshiExecutor` lines 248–534).
  - *Verified Finding:* Correcting Day 2's partial audit: `OrderRequest` in `src/pmbot/kalshi/async_exec.py` **already wires** `cancel_order_on_pause: bool = True`, `self_trade_prevention_type: str = "taker_at_cross"`, `order_group_id` forwarding, `reduce_only` (strictly validated with `immediate_or_cancel`), and expiry-only `extend_lease()` (`price=None` to preserve queue priority). The actual remaining gap in `AsyncKalshiExecutor` is only the **order-group lifecycle RPCs** (`create_order_group`, `reset_order_group`, `delete_order_group`) needed to provision and reset a server-side 15-second rolling contract limit group asynchronously.
  - *Concrete Hypothesis / Model Change:* Add async `create_order_group` / `reset_order_group` helpers to `AsyncKalshiExecutor` (and use `reduce_only=True` + IOC for emergency inventory flattens) prior to launching the SBE Demo Execution Gate.
  - *Status:* `implemented` (`create_order_group`, `trigger_order_group`, `reset_order_group`, and `delete_order_group` added to `src/pmbot/kalshi/async_exec.py` with Ed25519 signing tests in `tests/test_sbe_shield.py`).

### 2. Academic & Quantitative Microstructure Literature
- **Short-Dated Crypto Binary Jump-Diffusion & Pin-Risk Dynamics (SVCJ / Realized Quarticity Literature, 2025–2026):**
  - *Source:* Recent quantitative finance literature on ultra-short-dated crypto digital/binary options under Stochastic Volatility with Correlated Jumps (SVCJ) and realized-quarticity / bipower-variation jump detection.
  - *Verified Finding:* Near expiry, digital options exhibit Dirac-delta gamma spikes ("pin risk") where continuous-diffusion pricing severely underestimates discontinuous jump probability — disproportionately hurting higher-jump-beta altcoins during sudden spot bursts. This closely matches our 114-event Engine 3 shadow data, where **BTC (`+10.27%`, 95% CI `[+2.99%, +17.64%]`, sig)** and **SOL (`+7.88%`)** hold strong while **ETH (`−5.12%`)** bleeds on clustered jump sweeps.
  - *Concrete Hypothesis / Model Change:* Add a **short-window realized-jump / RV-spike throttle** (comparing 5s/30s realized variance vs trailing bipower/median vol on 5 Hz CF Benchmarks ticks) plus a wider near-expiry pin-risk strike buffer (`t < 15 min` near strike) in Engine 3. Launch Engine 3 Demo Gate **BTC-first**, holding ETH back until the jump-throttle backtest validates positive expectancy on our 150h+ tape.
  - *Status:* `split-verdict` (`scripts/replay_alpha_upgrades.py` on `156.65h` shadow DB / `761` trades across `119` events + `24.35h` / `1.14M` 5 Hz CF ticks): **(a) Near-expiry pin-risk filter `validated-tape`** — `is_pin_risk(tau <= 1800s, |z| <= 2.0)` lifted all-asset ROI `+6.71% → +8.18%` (95% CI `[+0.37%, +12.67%] → [+1.78%, +13.87%]`), flipped **ETH `−3.82%` → `+3.97%`**, and boosted **SOL `+6.77% → +9.35%`** (BTC `+8.82%`); **(b) Vol-regime insight** — VRP edge concentrates in elevated vol (`rv >= 0.80`: `+10.83%` to `+19.63%`, vs `rv < 0.80`: `−0.74%`); **(c) 30s bipower jump throttle `rejected`** — hurt tape-window ROI (`−5.54% → −12.18%`) because throttling high short-window vol cuts our best VRP fills.
- **Combinatorial Arbitrage & Marginal Polytope Consistency on Mutually Exclusive Event Brackets (Frank-Wolfe / Bregman Projection Literature, 2025–2026):**
  - *Source:* 2025–2026 prediction-market microstructure studies applying Frank-Wolfe + Bregman/KL projection over the marginal polytope to multi-bracket mutually exclusive events (`sum(p_i) != 1`) and logical implication ladders (`P(A) <= P(B)`).
  - *Verified Finding:* Multi-bracket partitions (`KXHIGH`, election/count brackets) and nested threshold ladders (`KXBTCD`, `KXEUIDCEPA-27-*` date/strike ladders) routinely violate simplex-sum (`sum = 1`) and monotonicity (`P(T_high) <= P(T_low)`) invariants during localized retail flow — creating both cross-strike adverse-selection leaks when a sibling strike sweeps first and clean fair-value anchors. Notice our Engine 1 shadow just observed simultaneous 33 ms sibling-ladder fills (`KXEUIDCEPA-27-27APR01` & `27OCT01`).
  - *Concrete Hypothesis / Model Change:* For 1D partitions and monotonic threshold ladders (no external MIP solver needed — exact isotonic / simplex projection runs in microseconds), compute a **cross-strike consistent fair price** across all active strikes in an event family before posting Engine 1 / Engine 4 quotes, pulling or shading any strike whose mid diverges sharply from its monotonic/simplex projection.
  - *Status:* `validated-tape` (`src/pmbot/microstructure.py` PAVA + Duchi simplex implemented & tested; replay caught `54/699` (`7.7%`) crypto ladder snapshots with `>= 1¢` monotonicity violations up to `24.65¢` and `8/141` (`5.7%`) weather partitions with `>= 5¢` simplex deviations up to `37.5¢`).

### 3. Empirical Tape & Shadow Replay Results (2026-12-10, `scripts/replay_alpha_upgrades.py`)
- **Bartlett–O'Hara "Optimism Tax" (Engine 1, `36` real fills across `156.65h`) — `validated-tape` (STRONGEST FINDING):**
  - **Passive YES bids (`18` fills, `$212.92` notional):** `−$135.00` MTM (**`−63.40%`**).
  - **Passive NO bids (`18` fills, `$487.46` notional):** **`+$39.86` MTM (`+8.18%` profit on trading alone, before LIP rewards!)**.
  - *Action:* Enforce strong NO-preference / asymmetric YES hurdle in Engine 1 Demo Gate & shadow.
- **Bartlett–O'Hara Signed-Flow SBE VPIN (`192,082` `TradeEvent`s across `24.35h` tape) — `needs-calibration`:**
  - Caught **3/3** tape-window Engine 1 fills (`VPIN = 1.00`, `signed_imbalance = ±1.00` adverse), including `KXEUIDCEPA-27-27APR01` (`−$13.50` MTM). However, fixed `V=50` buckets gave `mean_vpin = 0.93` across thin Kalshi books, so production VPIN triggers must use adaptive depth-scaled buckets + strict directional threshold (`>= 0.95` adverse) rather than naive `0.70`.
- **Feil–Nendel Logit-Space Reservation Pricing (`36` real Engine 1 fills) — `implemented`:**
  - On `28/36` tail fills (`mid < 0.25` or `> 0.75`), logit skew compresses boundary shift by `46%` (`1.38¢` vs `2.57¢` linear) while matching mid-band skew (`3.08¢` vs `3.47¢`). Ready for Engine 1 closing offers in Demo Gate.

---

## 2026-12-11 (Day 4 — Multi-Shard Order Groups, NOAA GEFS+ECMWF 82-Member Consensus & Fill-Timing Competing Risks)

### 1. Kalshi API & Execution Mechanics (`order_groups` Shard Scoping)
- **Multi-shard `order_groups` scoping (`(subaccount, exchange_index)`):** Kalshi's V2 `order_groups` documentation specifies that each order group is strictly bound to its `(subaccount, exchange_index)` tuple (e.g., shard `0` for LIP/Weather vs shard `2` for Crypto hourly ladders), and `GET /portfolio/order_groups?subaccount=...` filters per subaccount.
  - **Action (`implemented`):** Added optional `exchange_index: int | None = None` to `AsyncKalshiExecutor.create_order_group(...)` in `src/pmbot/kalshi/async_exec.py` (unit-tested in `tests/test_sbe_shield.py`) so live multi-engine deployment can run independent 15-second rolling circuit breakers per shard without cross-shard order rejections.

### 2. Academic Microstructure & Inventory Unwinding Literature
- **Voigt (2026), *"Optimal Market Making under Endogenous Information Risk in Prediction Markets"*:** Formulates multi-outcome / categorical covariance market making with both passive quote skewing and active IOC inventory unwinding when toxic inventory breaches a threshold.
  - **Action (`implemented` passive layer; `queued` IOC layer):** Wired automated Feil–Nendel logit-space post-only closing offers (`_unwind_open_inventory`, capped to exchange-confirmed `client.positions()`, up to `max_closing_offers=6`) into `src/pmbot/sbe_demo.py` so open Demo inventory actively unwinds toward flat rather than sitting indefinitely. Active IOC emergency unwind for toxic fills remains queued for replay evaluation.
- **Competing-Risks Fill Timing & Adverse Selection (Dec 2026):** Models limit-order fill hazard rate jointly with adverse-selection toxicity — fast fills (`fill_ts - placed_ts` short) carry systematically higher informed-flow toxicity than aged queue fills.
  - **Action (`validated` on `n=37` Engine 1 shadow fills):** Offline replay on `sbe_lp_fills × sbe_lp_quotes` confirmed a massive toxicity split specifically on NO-side liquidity provision: **fast `<30m` NO fills (`n=7`) lost `−$81.80` (`−43.05%` ROI)** vs **aged `>=30m` NO fills (`n=11`) making `+$57.81` (`+19.44%` ROI MTM on top of LIP rewards!)**, while YES fills lost across both horizons (`−14.76%` fast, `−64.94%` aged). Next engineering iteration: test pre-entry market-quietness / recent-trade-cooldown guard before posting opening NO quotes.
  - **Out-of-sample Engine 3 gate validation (`2026-12-11` afternoon storm):** During a 6-hour crypto volatility move where unfiltered Engine 3 shadow went `4/19` (`21.1%`, `−$105.65` / `−72.54%`), our Milestone 2/3 gate (`BTC + rv >= 0.80 + no-pin`) went **`1/1` (`100.0%`, `+$1.30` / `+14.94%`)**, blocking `3/18` (`−$106.95` / `−78.09%`) and lifting full post-QA ROI from `+3.77%` (`706/872`) to **`+17.03%` (`252/271`, `93.0%` win rate, `+$357.97`)**.

### 3. Practitioner Weather Ensemble Consensus (ECMWF 51 + NOAA GEFS 31 = 82 Members)
- **Multi-model ensemble bias cancellation:** Weather prediction-market practitioners emphasize that relying on a single NWP ensemble (even 51-member ECMWF IFS) leaves systematic local station bias (urban heat island / coastal inversion). Combining ECMWF IFS (`ecmwf_ifs025`, 51 members) with NOAA GEFS (`gfs025`, 31 members) and requiring multi-model consensus cuts single-model false positives before placing early-day maker quotes.
- **Live-verified zero-auth endpoint:** Confirmed `https://ensemble-api.open-meteo.com/v1/ensemble?...&models=gfs025` returns HTTP `200` with `31` live ensemble members per station (`temperature_2m_member01`..`member30` + control).
  - **Action (`implemented`):** Upgraded `src/pmbot/sbe_shadow.py` (`_weather_loop`) to log both `ecmwf_ifs025` (51 members) and `gfs025` (31 members) hourly into `sbe_weather_ensembles` (**82 combined ensemble members per station**) alongside Engine 4's `706/706` (`100.0%`, `+2.30%` ROI) Dec 3–10 late-day `favorite_maker` record.

### 4. Cross-Venue Maker-Fee & Market Structure Check
- **Kalshi vs Polymarket / ForecastEx fee landscape:** Verified Kalshi retains `0%` maker fees across standard/crypto/weather series while applying `quadratic_with_maker_fees` to select high-volume macro/sports series (CPI/GDP/Fed/NFL/NBA). Confirms our fail-closed `/series/fee_changes` + `/series/{ticker}` guard (`check_maker_fee_guard`) in `async_exec.py` and `sbe_demo.py` is the exact right defense against silent fee-schedule flips. **Status:** `validated`.

---

## 2026-12-12 (Day 5 — Kalshi `market_inactive` & Unaccepted-RFQ Token Costs, CFTC Incentive Oversight, & Empirical Dec 11 ECMWF+GEFS Calibration Audit)

### 1. Kalshi API & Execution Mechanics (`market_inactive`, RFQ Token Costs, Margin SBE)
- **Standardized `market_inactive` declines & unaccepted-RFQ rate-limit penalties:** Kalshi API updates standardize inactive-market rejections under `market_inactive` (alongside legacy `market_closed`), introduce FIX RFQ batch tagging (`RFQBatchId` Tag `21040`, `ShardFactor` 1–100), and penalize accounts that spam unaccepted RFQs via dynamic rate-limit token costs. Kalshi also offers `kalshi.margin.sbe.v1` for margin/perps alongside `kalshi.predictions.sbe.v1`.
  - **Action (`validated` & `implemented`):** Our closed-market guard in `src/pmbot/sbe_demo.py` (`status not in ("active", "open")`) already filters both `closed` and `inactive` markets cleanly, and our phased Day-1 live config (`src/pmbot/sbe_live.py`, `enable_rfq=False`) keeps RFQ quoting disabled until real counterparty acceptance rates are measured without burning write-rate tokens.

### 2. Prediction-Market Ecosystem & CFTC Oversight
- **CFTC incentive scrutiny & retail brokerage distribution:** In August 2026, CFTC's Division of Market Oversight warned DCMs against aggressive tiered volume incentives (wash-trading risk) and tightened Rule 40.11 event-contract guardrails, while Kalshi + brokerage integrations (Robinhood, ForecastEx) continue funneling heavy retail flow into CFTC-regulated event contracts.
  - **Relevance (`validated`):** Heavy retail order flow on Kalshi sustains the Bartlett–O'Hara YES-longshot optimism tax that makes our NO-side LIP (`+19.44%` MTM on aged NO fills) and late-day ASOS Weather (`808/808` = `100.0%`) edges structural rather than transient.

### 3. Academic Literature & Practitioner Weather Ensemble Calibration (Empirically Verified on Dec 11!)
- **Latent-belief HJB binary market making & weather calibration (arXiv 2026; `kalshi-weather-bot` builders):** Recent 2026 stochastic-control literature models binary inventory + settlement risk in latent belief / logit space (matching our Feil–Nendel logit closing offers), while both empirical Kalshi weather studies and open-source builders warn that **raw uncalibrated NWP ensembles suffer per-station grid-box vs ASOS bias and under-dispersion** — requiring per-station empirical bias + spread inflation before competing with market prices early in the day.
- **Empirical Dec 11 Calibration Audit (`n = 72` settled Kalshi `KXHIGH*` brackets, pre-15:00 UTC early-day forecasts from `sbe_weather_ensembles`):**
  - `ecmwf_ifs025` (51 members): Brier `0.2209` | `>=90%` stated conf: `41/51` (`80.4%`)
  - `gfs025` (31 members): Brier `0.2231` | `>=90%` stated conf: `40/49` (`81.6%`)
  - **`consensus_82` (ECMWF+GEFS combined):** Brier **`0.2060`** (beats BOTH single models!) | `>=90%` conf: `41/49` (`83.7%`)
  - **`both_agree_90` (strict dual-model agreement):** `>=90%` conf: `36/42` (**`85.7%`** — still ~10 pts overconfident vs `90–95¢` bids!)
  - Contrast with **ASOS-anchored late-day Engine 4 (`remaining_hours <= 6h`)**: **`808/808` (`100.0%`, `+2.39%` ROI)** Dec 3–11 + our first live Demo fill (`KXHIGHCHI-26DEC11-T41 no@0.95 ×2`) settled **`NO` (`+5.26%` win)**!
  - **Action (`implemented`):** Built `StationCalibration`, `calibrate_station_ensemble()`, and `fit_station_calibration()` in `src/pmbot/engines/weather_anchor.py` (unit-tested in `tests/test_sbe_live.py`) and locked live Engine 4 execution strictly to late-day ASOS (`<= 6h`) until 14+ days of multi-model history per station accrue to calibrate early-day forecasts.


---

## 2026-12-13 (Day 6 — Kalshi LIP Extended to Jan 2027, CFTC Final Rule 40.11 + CRA Challenge, Settlement Manipulation Theory, & Live-Verified 51-Member AI Weather Ensemble `ecmwf_aifs025`)

### 1. Kalshi API Changelog, WebSocket Buffer Limits & LIP Runway
- **Kalshi LIP extended through Jan 1, 2027 + Sports Prop Combo CLIFF:** Kalshi's flagship Liquidity Incentive Program (LIP) continues active through **January 1, 2027**, alongside a specialized Sports Prop Combo Component Legs LIP (CLIFF). API schema cleanups formally removed `functional_strike`, omit empty `strike_period`, and enforce strict `400` validation on `side` (`bid`/`ask`) across order creation/amendment/batch endpoints.
- **SBE `code 25: Subscription buffer overflow` & channel hygiene:** Verified live on production SBE that subscribing to unused high-throughput channels (`communications` = ~1,700 RFQ msg/s) causes Kalshi's server-side subscription buffer to overflow (`code 25` + `unsubscribed`).
  - **Action (`implemented`):** Gated `"communications"` subscription on `enable_rfq` and `feeds_ws` (`cfbenchmarks_value_5hz`) on `enable_crypto` in `src/pmbot/sbe_demo.py` & `src/pmbot/sbe_live.py`, cutting idle trading-socket message volume by >50% when RFQ/Crypto are disabled.

### 2. CFTC Regulatory Milestone (Dec 3–11, 2026)
- **CFTC Final Rule amending Reg 40.11 (Dec 4, 2026) & CRA Pushback (Dec 11, 2026):** The CFTC replaced temporary no-action letters with a permanent Reg 40.11 framework for event contracts (plus a Dec 3 retail marketing/customer-protection proposal), while Rep. Dina Titus introduced a Congressional Review Act (CRA) joint resolution targeting sports event contracts and Kalshi paused select political "mention markets" under scrutiny.
  - **Action (`validated`):** Confirms our strict Engine 1 LIP category exclusion (`exclude_categories: ["Sports", "Crypto", "Mentions"]`), insulating live market-making capital from both CRA sports litigation and sudden mention-market halts.

### 3. Academic Microstructure (`arXiv:2606.31675`) & AI Weather Ensemble (`ecmwf_aifs025`)
- ***"Settlement Manipulation in Prediction Markets"* (`arXiv:2606.31675`, June 2026):** Models adverse selection and spot-reference manipulation near binary settlement when underlying index venues are tradable — providing direct theoretical grounding for our Engine 3 near-expiry pin-risk gate (`tau <= 1800s & |z| <= 2.0`). **Status:** `validated`.
- **Practitioner Weather Bots & Live-Verified 51-Member AI Ensemble (`ecmwf_aifs025`):** Leading open-source Kalshi weather builders (`weatheredge-bot`, `weatherbots`, `polymarket-kalshi-weather-bot`) are combining physics NWP ensembles (`ECMWF IFS 51` + `NOAA GEFS 31`) with **ECMWF's AI Forecasting System Ensemble (`AIFS-ENS`)** and rolling NWS CLI Brier-score weighting.
  - **Live-verified zero-auth endpoint:** Confirmed `https://ensemble-api.open-meteo.com/v1/ensemble?...&models=ecmwf_aifs025` returns **HTTP `200` with `51` live AI ensemble members** (and `icon_seamless` returns `40` members), unlocking a **133-member physics+AI weather ensemble (`51 IFS + 51 AIFS + 31 GEFS`)** for early-day calibration. **Status:** `queued` (wire `ecmwf_aifs025` into `sbe_shadow.py` next engineering pass; keep live Engine 4 locked to `<= 6h` ASOS anchor where shadow holds `914/916` = `99.8%` and live Demo weather fills settled `2/2` = `100%` WIN).


---

## 2026-12-14 (Day 7 — Kalshi V2 `/amend` Total-Count Queue Semantics, Rothera/State Preemption Battles, Feil-Nendel `arXiv:2607.17991` Verification, & Live-Verified 164-Member 4-System Weather Grand Ensemble with NOAA `ncep_aigefs025`)

### 1. Kalshi API Semantics: V2 Order Amend (`count` = Total Max Fillable Quantity)
- **Kalshi V2 `POST /portfolio/events/orders/{id}/amend` queue & count rule:** Confirmed from Kalshi API docs (and live production `400 invalid_amend_quantity_for_order` rejections on partially filled closing orders) that `count` on `/amend` represents the order's **total** max fillable quantity (`filled + remaining`), *not* remaining unfilled contracts. Amending only `expiration_time` with unchanged total `count` strictly preserves queue priority; sending `remaining` after a partial fill requests a total size below already-filled contracts and fails with `400`. Submitting an identical payload returns `400 AMEND_ORDER_NO_OP`.
  - **Action (`implemented`):** Fixed `_lease_renew_loop()` via `_renew_due_leases_once()` in `src/pmbot/sbe_demo.py` to pass `lo.contracts` instead of `lo.remaining` to `extend_lease()`, with regression test in `tests/test_sbe_live.py`.

### 2. Prediction-Market Ecosystem & Regulatory Landscape
- **Market Concentration & Retail Distribution:** Kalshi commands ~75% of regulated U.S. event-contract volume (Kalshi + Polymarket >95% of peak Q4 volume); **Robinhood** now routes retail event-contract flow across **KalshiEX**, **ForecastEx**, and **Rothera** (co-owned by Robinhood and Susquehanna).
- **Escalating State Pushback vs. Federal Preemption:** State regulators and attorneys general (Michigan, Kentucky, Illinois, North Carolina, Nevada) are actively pushing state sportsbook licensing/taxation and jurisdiction blocks on sports event contracts, moving toward Supreme Court preemption review.
  - **Action (`validated`):** Reinforces our strict Engine 1 LIP category exclusion (`Sports`, `Crypto`, `Mentions`) and focus on economics, climate/weather, shipping, and macro binary markets insulated from state sportsbook actions.

### 3. Academic Microstructure (`arXiv:2607.17991`)
- **Feil & Nendel — *"Optimal Market Making in Prediction Markets"* (`arXiv:2607.17991`, July 2026):** Formalizes binary-contract stochastic optimal control balancing mark-to-market inventory risk and terminal settlement risk in latent belief (logit) space via an HJB fixed-point solution, proving substantial downside protection while preserving myopic expected profit.
  - **Action (`validated`):** Directly underpins our logit-space passive closing-offer layer (`compute_logit_closing_offer` + `compute_safe_closing_offer` post-sweep air-pocket guard), which already produced profitable live round-trip closes while blocking air-pocket dumps.

### 4. Weather Alpha & Live-Verified 164-Member 4-System Physics + Dual-AI Grand Ensemble
- **NOAA Operational `AIGEFS` (31 GraphCast AI Members) & AI Under-Dispersion Warning:** Top quantitative weather-market desks now pool **four independent ensemble systems** (**164 total members**: `ECMWF IFS 51` + `ECMWF AIFS 51` + `NOAA GEFS 31` + `NOAA AIGEFS 31`), using cross-system consensus (3/4 or 4/4 agreement) as a volatility filter while empirically calibrating AI outputs because machine-learning ensembles (`AIFS`/`AIGEFS`) exhibit **under-dispersion** (overconfident tight spread) beyond 24h lead times.
- **Live-verified zero-auth Open-Meteo endpoint:** Confirmed directly via HTTP `200`:
  - `ncep_aigefs025`: **31 live NOAA GraphCast AI ensemble members** (parsed natively by `fetch_open_meteo_ensembles()`).
  - Also verified `icon_seamless` (40 members) and `gem_global` (21 members) available if ever needed.
  - **Action (`implemented`):** Upgraded `src/pmbot/sbe_shadow.py` from 133 to **164 physics+dual-AI ensemble members** (`ecmwf_ifs025` 51 + `ecmwf_aifs025` 51 + `gfs025` 31 + `ncep_aigefs025` 31) to gather matched empirical Brier/dispersion calibration data against NWS CLI settlements before enabling any early-day weather quoting (live Engine 4 stays locked to `<= 6h` ASOS anchor, now `1,016/1,018` = `99.8%` in shadow).



## 2026-12-15 (Day 8) — CFTC Final Rule, Market-Maker Price Reading, Kalshi Schema Hygiene & First Zero-Leakage 164-Member Weather Ensemble Calibration

### 1. Kalshi API & SBE Schema Hygiene (Live-Verified)
- **Market expiration field migration (`expiration_time` → `latest_expiration_time`) & Margin SBE subprotocol:** Kalshi deprecated legacy market-level `expiration_time` in favor of `latest_expiration_time` (plus `expected_expiration_time` and `close_time`), and added a separate `kalshi.margin.sbe.v1` subprotocol for perpetual futures alongside `kalshi.predictions.sbe.v1` (with SBE channels including `orderbook_delta`, `trade`, `ticker`, `fill`, `user_orders`, `cfbenchmarks_value`, `pyth_value`).
- **Direct verification:** Queried Kalshi `/markets?limit=1` directly (confirmed `close_time`, `expected_expiration_time`, `latest_expiration_time` returned) and audited `src/pmbot/` (zero deprecated market `expiration_time` reads; all 4 `expiration_time` fields in `client.py`/`async_exec.py` are V2 order-lease expiries).
  - **Action (`validated`):** No schema break; keep `expected_expiration_time` / `close_time` guard intact.

### 2. Prediction-Market Ecosystem & Regulatory Landscape (December 2026)
- **CFTC December 2026 Final Rule & Consumer-Protection Proposal:** Under Chairman Michael Selig, the CFTC approved its final event-contract rule governing restricted areas (terrorism, assassination, war, illegal gaming) and "contrary to the public interest" determinations, while proposing federal consumer-protection restrictions on retail promotional bonuses/marketing; Kalshi and Polymarket tightened CFTC Reg 180.1 insider/self-influence rules while state gaming preemption battles continue.
  - **Action (`validated`):** Reinforces keeping Engine 1 LIP strictly away from Sports/Mentions/Crypto and prioritizing durable economic/climate/weather contracts; monitor geopolitical maritime-shipping series for both adverse selection and listing durability.

### 3. Academic Microstructure: Price Reading & Binary Order-Book Anatomy
- **Barzykin et al. — *"Optimal Quoting under Adverse Selection and Price Reading"* (updated 2026) & *"The Anatomy of a Decentralized Prediction Market"* (`arXiv:2604.xxxxx` / `SoK arXiv:2510.15612`):** Formalizes "price reading" (where a market maker's aggressively skewed closing/inventory quotes leak directional inventory to informed takers) alongside binary-market stylized facts: longshot spread premiums and depth decay into expiration.
  - **Action (`implemented` / `queued`):** Live 52h telemetry confirmed opening `YES` LIP quotes suffered a `4.0×` higher fill rate than `NO` (`7.35%` vs `1.86%`) — shipped strict `lp_no_only = True` and raised `max_closing_offers` `6 → 24` (`54a397a`) so held positions always rest passive logit closing offers without starving new fills. Keep passive `max_improve_ticks = 1` closing discipline to avoid price-reading leakage.

### 4. Practitioner Weather Alpha & First Empirical Zero-Leakage 164-Member Calibration
- **Zero-leakage & station-bias discipline (`JHenzi/weatherbots`, `weatheredge-bot`, `rodlaf/KalshiMarketMaker`, *Predict & Profit*):** Public post-mortems warn that (a) backtesting weather models against afternoon/final NWS snapshots creates fatal label leakage, and (b) gridded NWP forecasts carry systematic local biases relative to official airport ASOS/NWS CLI stations, requiring rolling 30–60d station-level debiasing before quoting early-day brackets.
- **Action (`implemented` & `measured`):** Shipped `src/pmbot/engines/weather_calibration.py` + `scripts/calibrate_weather_ensembles.py` + `tests/test_weather_calibration.py` to score our stored 164-member ensemble (`IFS 51 + AIFS 51 + GEFS 31 + AIGEFS 31`) at strict pre-cutoff horizons (`day_ahead` 00:00 LST, `morning` 08:00 LST, `midday` 12:00 LST) against finalized Kalshi NWS CLI settlements and point-in-time Kalshi market mids.
  - **First live empirical findings (Dec 10–14, 366 settled markets, strict pre-cutoff):**
    - **Raw uncalibrated ensembles trail Kalshi market prices** (`morning` `grand_ensemble` Brier `0.1284` vs Kalshi `0.0800`, `+0.0483` worse across `n=42` city-days / `247` markets) for two quantified reasons: (1) a consistent **`−1.05°F` to `−1.31°F` cold bias** across every model vs official NWS CLI highs (hourly gridded maxes miss sub-hourly airport peaks), and (2) severe **physics under-dispersion** (`IFS` `day_ahead` spread-skill `0.33`, `51%` 80%-PI coverage; `GEFS` spread-skill `0.36`, `38%` coverage).
    - **`ecmwf_aifs025` (51 AI members) strongly outperformed both physics models** (`day_ahead` MAE `1.47°F`, RMSE `1.76°F`, spread-skill `0.76`, `79%` 80%-PI coverage, Brier `0.0942` vs `IFS` `0.1467` and `GEFS` `0.1593`, `n=14` city-days / `80` markets), though even raw `AIFS` still trails Kalshi (`0.0694`) before station debiasing.
    - **Decision:** Keep live Engine 4 strictly locked to `<= 6h` ASOS hard-bound/late-day quoting (which just finalized **`2/2` = `100%` live `+$2.64`** and **`1,118/1,120` = `99.8%` shadow**) until 14+ days of matched 4-system station-debiased out-of-sample Brier beats Kalshi.

### 5. Live Sports Microstructure: Engine 2 Parlay Leg Book-Emptied Guard (Shadow Only)
- **NFL Replay-Review Liquidity Collapse Mechanism:** High-frequency (1 Hz) Kalshi order-book studies of NFL games document that during high-leverage replay reviews, top-of-book depth collapses to `3–6%` of pre-review liquidity as informed makers pull quotes before broadcast viewers react. A parlay/RFQ maker pricing a multi-leg combo from stale or artificially floored leg snapshots gets picked off on the paused leg.
- **Code & Live-API Audit Findings (`sbe_shadow.py` / `/markets`):**
  - `_fetch_leg_quotes()` previously defaulted missing `yes_bid_size_fp`/`yes_ask_size_fp` to `50` and floored `depth` at `10.0`, rendering `min_leg_depth = 10.0` unreachable.
  - Kalshi `/markets?tickers=...` returns `category=None` on individual market objects; enforcing a Sports-only TTL therefore requires resolving series prefixes through the `/series` catalog (`4,453` Sports series), already fetched at zero incremental HTTP cost by `_select_lp_candidates()`.
  - **Measured `/markets` rate-budget check (live peak-evening SBE tape, `~230 independent RFQs/s`, `96.5%` Sports legs):** Tightening Sports leg freshness from `120s` to `15s` increases steady-state leg fetches from `16.4` to `48.3 legs/s` (`0.97 req/s` at 50-ticker batching; `~1.4 req/s` with coalescing) — `< 5%` of Kalshi's `30 reads/sec` account budget. Adding a `0.25s` coalesce window and `0.25s` minimum fetch interval caps shadow leg fetches hard at `<= 4.0 req/s` (`<= 200 legs/s`), guaranteeing ample read headroom for `sbe-live`.
- **Action (`implemented` — shadow only, live Engine 2 remains OFF):**
  - Removed the `or 50` default and `max(depth, 10.0)` floor in `_fetch_leg_quotes()` so missing or thin leg books fail `insufficient_leg_depth`.
  - Added pure `check_leg_book_emptied()` in `src/pmbot/engines/rfq_pricer.py` and a bounded 10-minute per-leg depth history in `src/pmbot/sbe_shadow.py`, rejecting RFQs with `leg_book_emptied` whenever a leg's depth drops below `25%` (`min_depth_drop_ratio=0.25`) of the median of its earlier in-window snapshots (`>= 3` samples required).
  - Applied `15s` Sports TTL (`120s` non-Sports) with `/series` category mapping and enriched `sbe_rfq_signals.legs_json` with per-leg `bid`, `ask`, `depth`, `trailing_median`, and `snapshot_age_s`.
  - **Live-Shadow Validation Plan:** Evaluate `sbe_rfq_signals` after Thursday's NFL game (`KXNFLGAME-26DEC17SFLAC`, Dec 17) and the Dec 19–20 slate: count NFL-leg RFQs seen, match `leg_book_emptied` skips against play-by-play replay reviews, measure false-alarm rate outside stoppages, and decide whether the `0.25` threshold needs adjustment.

---

## 2026-12-16 (Day 9) — Kalshi 24h vs 168h LIP Program Periods, `arXiv:2602.19520` Domain Calibration, Mid-Dec SCOTUS/APA Filings, & Live `KMIA` ASOS Sensor-Glitch Oracle Anomaly

### 1. Kalshi API Changelog & Live-Verified LIP Program Duration Split
- **API Updates (Dec 2026):** `GET /events`, `/events/multivariate`, and `/events/{event_ticker}` now expose `strike_period` (returning `""` when not period-struck); FIX zero-fill IOC cancellations explicitly tag `Text(58) = IMMEDIATE_OR_CANCELLED`; Margin REST adds exit-trigger slippage caps (`stop_loss_slippage_bps`, `take_profit_slippage_bps`) and subaccount-scoped order routing (`0` primary, `1–63` numbered).
- **Direct Live Verification of Kalshi LIP Program Cadence (`/incentive_programs?status=active`):** Active Kalshi LIP programs split sharply between **7-day (`168h`) pools (126 of 200 scanned)** and **24-hour (`05:00Z → 05:00Z`) daily pools (46 of 200)**, including high-profile `$100/day` series (`KXTRUMPACT-*`, `KXSUEZWEEKLY-*`, `KXHORMUZWEEKLY-*`). Each individual program ID carries its own **$1.00 minimum payout floor**; Kalshi resets the accrual clock at `05:00Z` on 24h programs.
- **Concrete Codebase Bug Caught & Fixed (`src/pmbot/sbe_demo.py`):** `_select_prod_lip_candidates_sync()` was feeding **all-time cumulative** `_last_accrued_by_ticker` into `lp.market_reasons()` (`committed`) and `lp.rank(..., accrued=...)` instead of **current-program-period** accruals (`start_ts <= ts <= end_ts`). On Dec 15–16, stale Dec 13–14 accruals tricked Engine 1 into treating newly reset 24h programs as already committed/payable (`accrued >= $1.00`), bypassing both `min_hours_left_in_program` and `min_expected_payout = $1.50` and forfeiting all Dec 15 daily accruals below `$1.00`.
  - **Action (`implemented`):** Added `compute_program_accruals()` and `load_recent_lp_accrual_entries()` so Engine 1 passes strictly current-period (`start_ts <= ts <= end_ts`) accruals and commitments into `lp.rank()`/`lp.market_reasons()`, plus `lp_period_payable_mkts` heartbeat telemetry and a partial-fill `rest_fill_sync` SQLite status fix.

### 2. Prediction-Market Ecosystem & Regulatory Shifts (Mid-December 2026)
- **Federal-State Preemption Escalation:** Following the Dec 4 CFTC Final Rule (Reg 40.11 + Appendix F), Kalshi petitioned the U.S. Supreme Court in mid-December 2026 to vacate adverse Sixth and Ninth Circuit rulings (Ohio, Tennessee, Nevada), while a bipartisan coalition of 24 states filed an Administrative Procedure Act (APA) challenge to the CFTC rule and Minnesota enforced state election-contract restrictions. Q3 2026 regulated US event-contract volume reached `$172.5B`, with Kalshi and Polymarket holding >95% of Q4 volume.
  - **Action (`validated`):** Reinforces keeping live Engine 1 strictly out of `Sports`, `Mentions`, and `Crypto` LIP pools and anchoring live edge in objective economic/weather/macro contracts.

### 3. Academic Microstructure: Domain-Specific Calibration (`arXiv:2602.19520`)
- **Le (2026) — *"Decomposing Crowd Wisdom: Domain-Specific Calibration Dynamics in Prediction Markets"* (`arXiv:2602.19520`, ~353M trades across 429k contracts on Kalshi & Polymarket):** Demonstrates that prediction-market calibration is non-uniform across event domains, time-to-resolution horizons, and trade sizes. Political contracts exhibit persistent **underconfidence** (chronic compression toward 50%) that is amplified by large trades specifically on Kalshi.
  - **Action (`validated`):** Explains why passive maker quoting on headline political/geopolitical series faces sharper sudden repricing risk than objective weather/crypto brackets; supports continuing strict `lp_no_only = True` + current-period `$1.50` payout floor discipline.

### 4. Practitioner Signal & Live Verification: ASOS METAR Sensor-Glitch Oracle Problem (`KMIA 2026-12-15`)
- **The METAR Sensor-Glitch Vector:** Practitioner writeups highlight an "oracle hazard" in automated airport weather trading: single-station METAR/ASOS sensor glitches produce spurious temperature readings that trigger false hard-bound bets before NWS human quality control excludes them from the official CLI settlement report.
- **Directly Verified on Our Own Tape (`KMIA 2026-12-15`):** At `16:49Z`, `SPECI KMIA 151649Z ... 28/18 ... RMK AO2 $` (no `T`-group, carrying the `$` maintenance indicator) spiked **`+9.36°F`** to `82.40°F` from `15:53Z` (`73.04°F`), was corrected 4 minutes later by `METAR KMIA 151653Z COR` back to `73.94°F`, yet echoed into `160453Z`'s automated `402830200 $` 24-hour max (`82.94°F`) before NWS QC rejected the glitch and finalized official CLI at **`79°F`** (`KXHIGHMIA-26DEC15-B79.5 = YES`). While our `weather_max_market_disagreement = 0.25` live guard blocked any real-money loss, shadow Engine 4 falsely flagged `B79.5` `hard_state = 'dead'` (`fair = 0.0`) and `B83.5` `fair = 0.998`.
  - **Action (`implemented`):** Added isolated single-observation spike rejection and unconfirmed-`24h_max` (`4xxxxxxxx`) anomaly filtering to `summarize_climate_day()` in `src/pmbot/engines/weather_anchor.py`, surfacing `has_sensor_anomaly` on `WeatherEventReport` so `select_weather_execution_candidates()` and `_cancel_stale_weather_orders()` in `src/pmbot/sbe_demo.py` refuse/pull quotes on stations with detected sensor anomalies. Also fixed a silent **`400`-row batch truncation bug** discovered during 17-station verification in `fetch_metar_observations()`: `aviationweather.gov/api/data/metar` hard-caps responses at `400` rows across all requested stations (silently dropping morning highs when querying 17 stations × 48h in one call); chunking to `<= 3` stations per request with adaptive split on `>= 380` rows guarantees complete 48h METAR coverage across all 17 cities.
- **Day 9 Weather Calibration Update (`scripts/calibrate_weather_ensembles.py`, 516 settled markets through Dec 15):** All raw uncalibrated ensembles continue to trail Kalshi (`morning` `grand_ensemble` Brier `0.1357` vs Kalshi `0.0719`, `n=62` city-days / `364` markets). Newly tracked `ncep_aigefs025` (NOAA GraphCast AI) shows a stark **`−3.22°F` to `−4.18°F` cold bias** (`MAE 3.42°F–4.23°F`, Brier `0.198–0.232`, `cov80` `20%–37%`, worst at high-elevation stations like `KDEN` `43.5°F` vs `47.6°F–47.9°F`), confirming that early-day ensemble quoting must wait for rolling per-station bias/dispersion calibration while live Engine 4 stays strictly locked to `<= 6h` ASOS hard-bound quoting.


---

## 2026-12-17 (Day 10) — Breaking Dec 24 Kalshi REST `/amend` `count + price` Rule, 35-Day Historical Cutoff, `arXiv:2609.23969` Weather Benchmark, & `arXiv:2607.17991` Binary MM

### 1. Kalshi API Changelog (Directly Verified at `docs.kalshi.com/changelog` & `GET /historical/cutoff`)
- **Breaking Change — December 24, 2026 (REST / FIX / Predictions / Margin):** Kalshi now requires sending **both `count` and `price`** on every REST order amendment (`POST /portfolio/events/orders/{order_id}/amend`), FIX Cancel/Replace (`35=G`, tags `38` + `44`), and binary FIX template 202. Explicitly: *"To change only the expiry, repeat both values."*
  - **Proactive Fix Caught 7 Days Before Breakage (`implemented`):** Audited the entire codebase and found that while legacy `KalshiClient.extend_order` already repeated `price`, our modern SBE executor (`AsyncKalshiExecutor.extend_lease()` in `src/pmbot/kalshi/async_exec.py` and `SBEDemoGateRunner._renew_due_leases_once()` in `src/pmbot/sbe_demo.py`) passed `price=None` (omitting `"price"` from the `/amend` payload). Starting Dec 24, every SBE lease renewal would have failed with HTTP 400 and forced 15-minute order expiry churn. Updated `amend_order()` and `extend_lease()` to require and always serialize the unchanged YES-book limit `price` (`lo.price` for `yes`/`bid`, `1.0 - lo.price` for `no`/`ask`) alongside total `count` (`lo.contracts`), with full unit-test coverage.
- **Historical Lookback Shortening — December 17, 2026:** Kalshi began gradually shortening the live REST lookback window for settled markets, candlesticks, trades, fills, and settled positions from **60 days down to 35 days** (order lookback unchanged). Directly verified `GET /historical/cutoff` live today: `market_settled_ts = 2026-10-18T00:00:00Z`, `trades_created_ts = 2026-10-18T00:00:00Z`, `orders_updated_ts = 2026-12-03T00:00:00Z`.
  - **Action (`queued`):** Our weather calibration script (`scripts/calibrate_weather_ensembles.py`) caches settled markets locally (`data/weather_settlement_cache.json`), so active days stay intact; add `/historical/markets` fallback if older (>35d) backfills are ever needed.

### 2. Prediction-Market Ecosystem & Regulatory Developments (Mid-Dec 2026)
- **Federal-State Jurisdiction & Scale:** Ahead of the CFTC's February 2027 effective date for its Dec 4 Regulation 40.11 / Appendix F event-contract rule, Kalshi petitioned the U.S. Supreme Court to vacate adverse 6th and 9th Circuit rulings while 24 states challenge the rule under the APA and Michigan reached a regional injunction settlement with Kalshi. Meanwhile, institutional scale continues accelerating (Kalshi closed a reported $1B round as CME Group and ForecastEx expand event-contract infrastructure).
  - **Action (`validated`):** Keeps live capital safely insulated from sports/state-litigation risk by holding Engine 1 strictly to non-Sports/non-Mentions/non-Crypto LIP pools and Engine 4 to NWS-settled weather brackets.

### 3. Academic Microstructure: Weather Forecast Efficiency (`arXiv:2609.23969`) & Binary Optimal MM (`arXiv:2607.17991`)
- **Crosier (Sept 2026) — *"Prediction Markets Beat the Weather Forecast on Tomorrow's High Temperature"* (`arXiv:2609.23969`, 5 years of Kalshi hourly data across 7 U.S. cities):** Shows that Kalshi daily high-temperature markets beat the National Blend of Models (NBM) in 6 of 7 cities — by ~10% in RMSE within the very first hour of trading — and that NBM moves **4× farther toward the Kalshi market** between postings than Kalshi moves toward NBM.
  - **Directly Confirmed by Our Day 10 Calibration (`scripts/calibrate_weather_ensembles.py`, `666` settled markets through Dec 16):** Raw uncalibrated ensembles continue trailing Kalshi sharply at every horizon: `morning` `grand_ensemble` Brier `0.1384` vs Kalshi **`0.0776`** (`n=479`, `−1.54°F` bias, `cov80=63%`), `midday` `0.1468` vs **`0.0667`** (`n=563`), and `ncep_aigefs025` `−3.37°F` to `−3.97°F` cold bias (`Brier 0.201–0.218`). Validates **never** quoting raw early-day NWP forecasts against Kalshi's efficient market price; live Engine 4's real edge is strictly real-time 5-minute NWS ASOS observation anchoring inside `<= 2h` (`open`) / `<= 6h` (`dead`/`locked`) with `1.0°F` CLI rounding buffer (already shipped in `9ed9eea`).
- **Feil & Nendel (July 2026) — *"Optimal Market Making in Prediction Markets"* (`arXiv:2607.17991`):** Formalizes HJB stochastic control in latent belief/logit space to jointly price binary settlement jump risk and mark-to-market inventory skew (the same theoretical foundation already wired into our Engine 1 closing-offer logit skew).

### 4. Practitioner Signals & Live Architecture Lesson: Halted-State Resilience & 5-Min ASOS Latency
- **Practitioner Consensus on Weather & RFQ:** Open-source Kalshi weather and RFQ writeups emphasize two structural realities we just observed firsthand: (a) NWS ASOS 5-minute streams (and final `CLI` text parsing) dominate stale hourly METAR feeds during evening fronts (validated by our Dec 16 `KMIA` loss and `9ed9eea` 5-min NWS merge fix), and (b) single-market vs multivariate combo RFQs attract distinct quoter populations, with combo makers pricing aggressively tight (`0.62¢` median vs `p_mid` on our post-`91a0b32` tape of `802` traded RFQs, keeping Engine 2 strictly OFF on live).
- **Operational Hardening (`implemented`):** Fixed a startup-while-halted crash-loop bug in `SBELiveRunner.run()` (`src/pmbot/sbe_live.py`) where `self.aclose()` closed the risk DB before returning `self.risk.halted_reason` (exposed by an OS `apt-daily-upgrade` service restart while `daily_loss`-halted). `SBELiveRunner` now enters a clean read-only halted monitor loop (`_run_halted_monitor`) that places zero orders and creates zero order groups while continuing 60s zero-drift reconciliation and live settlement/equity telemetry.


---

## 2026-12-18 (Day 11) — Kalshi Dec 24 RFQ Access Control & `/historical/markets` Fallback, CFTC Volume-Tier Rebate Proposed Rule, `arXiv:2606.04217` Polymarket-v1 Adverse Selection, & TNF `leg_book_emptied` Field Evaluation

### 1. Kalshi API Changelog & Historical Cutoff Hardening (Directly Verified at `docs.kalshi.com/changelog`)
- **RFQ Access Control — December 24, 2026:** Reading an individual RFQ or RFQ batch by ID (`GET /communications/rfqs/{rfq_id}`, batch lookups) now requires the same account permissions as listing RFQs, returning `403 permission_denied` for applicant/unapproved accounts. Our bots read RFQs passively via the public SBE feed and never call those REST read-by-ID endpoints (zero breakage). SBE v1 schemas remain unchanged (templates `1–9`, `16–27`, `32–34`).
- **35-Day Live `/markets` Lookback Hardening (`implemented`):** Following Kalshi's Dec 17 shortening of live `/markets` settled lookback from 60 days down to 35 days, verified directly that `GET /historical/markets?event_ticker=...` returns the identical `markets` JSON schema (`ticker`, `strike_type`, `floor_strike`, `cap_strike`, `result`) for pre-cutoff events (e.g., `KXHIGHNY-26OCT01`). Added automatic `/historical/markets` fallback in `scripts/calibrate_weather_ensembles.py` (`_fetch_event_markets()`) when live `/markets` returns empty, backed by a unit test in `tests/test_weather_calibration.py`.

### 2. Prediction-Market Regulatory & Market-Structure Watch (Late Dec 2026)
- **CFTC December 2026 226-Page Proposed Rule (*"Regulation Customer Protection & Identification"*):** Proposes strict scrutiny on Designated Contract Market (DCM) volume-tier and threshold rebate programs, noting that volume-threshold rebates *"presumptively fail"* compliance unless proven free of wash/manipulation incentives.
  - **Action (`monitored`):** Watch Kalshi LIP/DLP fee and rebate program disclosures heading into 2027; reinforces building durable non-rebate alpha (objective NWS ASOS late-day weather anchoring and regime-gated volatility strategies) alongside LIP quoting rather than relying purely on incentive rebates.

### 3. Academic Microstructure: High-Spread Adverse Selection (`arXiv:2606.04217`), Cross-Venue HF Feeds (`arXiv:2607.26245`), & Deadline Leakage (`arXiv:2605.02286`)
- **Polymarket-v1 Database (`arXiv:2606.04217`, >1B trades across >200k prediction markets):** Demonstrates two key microstructure facts directly relevant to passive quoting: (a) classical equity tick-rule and Bulk Volume Classification (BVC) heuristics systematically misestimate VPIN and order-flow imbalance (OFI) in binary prediction markets, and (b) **high-spread niche markets disproportionately attract informed traders rather than uninformed noise traders** — directly explaining why wide-spread geopolitical/event LIP contracts experience sharp adverse selection even when quoting passively on the NO side.
- **Complementary 2026 Literature:** `arXiv:2607.26245` (*"OpenMarket"*) releases a synchronized Polymarket-Binance high-frequency crypto dataset confirming short-horizon cross-venue lead-lag; `arXiv:2605.02286` (*"Deadline-Resolved Information Leakage"*) models accelerating informed arrival as resolution deadlines approach.
  - **Action (`validated`):** Reinforces strict `lp_no_only = True`, current-period `$1.50` LIP payout floor discipline, and avoiding wide-spread binary headline event exposure near catalyst deadlines.

### 4. Empirical Validation: Day 11 Weather Calibration (`816` Settled Markets) & TNF `leg_book_emptied` Field Study
- **Day 11 Multi-System Weather Calibration (`scripts/calibrate_weather_ensembles.py`, `816` settled markets / `119` city-days through `2026-12-17`):** Every raw uncalibrated NWP/AI ensemble still trails Kalshi's market Brier score by `+0.054` to `+0.128` across all horizons:
  - `day_ahead`: `grand_ensemble` Brier `0.14177` vs Kalshi **`0.07375`** (`n=582`, bias `−1.77°F`, `cov80=0.65`)
  - `morning`: `grand_ensemble` Brier `0.13546` vs Kalshi **`0.07447`** (`n=627`, bias `−1.65°F`, `cov80=0.65`)
  - `midday`: `grand_ensemble` Brier `0.14529` vs Kalshi **`0.06406`** (`n=713`, bias `−1.84°F`, `cov80=0.58`)
  - `ncep_aigefs025` maintains a persistent `−3.44°F` to `−3.87°F` cold bias (`Brier 0.192–0.199`, `cov80=0.38–0.39`).
  - **Action (`validated`):** Keep live Engine 4 strictly on `9ed9eea` real-time 5-minute NWS ASOS late-day hard-bound anchoring (`1/1` live post-`9ed9eea` settlement won on `KXHIGHCHI-26DEC17-B36.5`, `$0` fees).
- **TNF `KXNFLGAME-26DEC17SFLAC` `leg_book_emptied` Evaluation (Shadow Engine 2, `5,372` NFL-leg RFQs = `3,869` pre-game + `1,503` in-game):** While `leg_book_emptied` fired cleanly during all 5 Q1–Q2 moneyline price shocks (`>= 2.5¢` in `<= 90s`) and late Q4 spread/prop collapses, **in-game quiet play triggered at `33.0%` (`440/1,333`) vs `33.8%` (`53/157`) during shocks** because `min_depth_drop_ratio = 0.25` has no absolute depth ceiling (`98/126 = 77.8%` of in-game moneyline triggers still had `depth >= 1,000` contracts when a large MM shifted 1 tick off the inside). Lowering the ratio alone (`0.25 → 0.05`) does not separate quiet play from stoppages; if Engine 2 is ever reconsidered for live quoting (currently strictly OFF; `post-d37b6f9` `sbe_rfq_outcomes`: `3/92 = 3.3%` would-win, median winning-maker margin `0.57¢` vs Engine 2's `5.31¢`), pair the relative depth-drop check with an absolute thinness cap (`depth < 250`, or spread widening `>= 3¢`).


---

## 2026-12-19 (Day 12) — Kalshi Dec 24 `409 order_in_progress` & `GET /dlp_programs` Direct Verification, `arXiv:2612.15568` & `arXiv:2604.24366` Microstructure, & Engine 2 Per-Game Sports Cap

### 1. Kalshi API Changelog (Directly Verified at `docs.kalshi.com/changelog` & `GET /dlp_programs`)
- **Create Order `409 order_in_progress` — December 24, 2026 (`REST / Predictions`):** `POST /portfolio/events/orders` (and one-order batches) can now return `409 order_in_progress` if an identical request with the same `client_order_id` is still in flight; clients must wait for the original response or inspect order state before retrying.
  - **Codebase Audit (`validated`):** Audited both `AsyncKalshiExecutor.create_order` / `batch_create_orders` (`src/pmbot/kalshi/async_exec.py`) and `KalshiClient.create_order` (`src/pmbot/kalshi/client.py`); all order-creation endpoints already pass `retry=False`, so neither runner blindly retries in-flight `client_order_id` submissions.
- **Public DLP Programs Endpoint (`GET /dlp_programs`):** Directly queried `GET https://api.elections.kalshi.com/trade-api/v2/dlp_programs` (HTTP 200), returning `{"bidding_periods":[],"incentivized_series":[]}` — endpoint is live and currently empty (zero active DLP rounds or incentivized series).
  - **Hypothesis / Action (`queued`):** Once Kalshi populates `incentivized_series` with `selected_dlps`, institutional DLPs will crowd spreads and dilute retail LIP share in those series; monitor `GET /dlp_programs` periodically and consider de-prioritizing DLP-crowded series in Engine 1 LIP selection once active rounds appear.

### 2. Prediction-Market Ecosystem & Regulatory Developments (Dec 2026)
- **Dual Federal Framework Crystallizing:** Following the Dec 3 CFTC customer-protection proposal (*"Regulation Customer Protection & Identification"*, scrutinizing volume-based rebates and marketing/influencer liability) and the Dec 4 Final Rule (Reg 40.11 preserving sports event contracts subject to 90-day review), Kalshi continues institutional expansion (reported $1B raise / broker distribution) while Polymarket scales regulated US-facing infrastructure.
  - **Action (`validated`):** Confirms long-term resilience of regulated non-Sports/objective LIP + NWS weather strategies without depending on promotional volume rebates.

### 3. Academic Microstructure: 766M-Trade Efficiency Study (`arXiv:2612.15568`) & Binary LOB Anatomy (`arXiv:2604.24366`)
- ***"How Efficient Are Prediction Markets? Evidence from 766 Million Polymarket Trades"*** (`arXiv:2612.15568`, Dec 2026): Demonstrates that deep, heavily traded markets are tightly calibrated and efficient, whereas apparent pricing anomalies and arbitrage concentrate in thin, low-volume markets where spreads and execution friction consume theoretical edge.
- ***"The Anatomy of a Decentralized Prediction Market"*** (`arXiv:2604.24366`, 2026): Documents longshot spread premiums, uniform-grid depth profiles distinct from equity LOB decay, and systematic measurement bias when inferring trade direction without ground-truth fill records.
  - **Action (`validated`):** Directly explains both (a) why Engine 2's 5¢ safety margin wins `< 5%` of traded combo RFQs (deep/competitive combo makers price within `~0.5¢` of `p_mid`), and (b) why live Engine 1 and Engine 4 must stay strict on maker-only (`$0` fee) execution, liquidity floors, and `lp_no_only = True`.

### 4. Practitioner Signals, Day 12 Weather Calibration (`918` Settled Markets), & Engine 2 Per-Game Sports Cap (`24a628d`)
- **Practitioner Consensus (2026 GitHub / Reddit Post-Mortems):** Open-source Kalshi bot builders converge on three lessons already built into our stack: (a) 4-family 164-member ensembles (GFS, AIGEFS, ECMWF IFS, ECMWF AIFS) plus consensus filtering instead of single-run point forecasts, (b) avoiding sub-10¢ "penny traps" where thin books magnify adverse selection, and (c) strict separation of order submission vs confirmed fill state with exchange-as-source-of-truth reconciliation.
- **Day 12 Weather Calibration (`scripts/calibrate_weather_ensembles.py`, `918` settled markets / `136` city-days through `2026-12-18`):** Every raw uncalibrated NWP/AI ensemble still trails Kalshi sharply at all horizons (`day_ahead` `grand_ensemble` Brier `0.14407` vs Kalshi **`0.07438`**, `n=679`; `morning` `0.13826` vs **`0.07720`**, `n=725`; `midday` `0.14780` vs **`0.06723`**, `n=813`; `ncep_aigefs025` `−3.68°F` to `−4.07°F` cold bias, Brier `0.198–0.204`). Live Engine 4 remains strictly on `9ed9eea` 5-min NWS ASOS late-day hard-bound anchoring.
- **Per-Game Sports Exposure Cap Shipped on Shadow & Demo (`24a628d`, `implemented` — live Engine 2 remains OFF):** Added `max_bankroll_pct_per_game = 0.10` (`$50` of `$500` bankroll), `extract_sports_game_key()`, `rfq_quote_max_loss_usd()`, and typed `GameExposureTracker` across `src/pmbot/engines/rfq_pricer.py`, `src/pmbot/sbe_shadow.py`, and `src/pmbot/sbe_demo.py`, plus plain-English labels for `game_exposure_cap` and `leg_book_emptied` in `src/pmbot/web/static/js/views/engine2.js`. In live shadow verification, `84,433` same-game parlay over-concentration requests were capped across `87` active games with max single-game exposure strictly bounded at `$49.56 <= $50.00`.



---

## 2026-12-20 (Day 13) — Optimal Binary Market Making (`arXiv:2607.17991`), Competing-Risks Adverse Selection (`arXiv:2612.12087`), 1,008-Market Weather Calibration, & Event-Wide Ladder Disagreement Gate (`7d53cce`)

### 1. Kalshi API Changelog & Endpoint Verification (Directly Verified at `docs.kalshi.com/changelog` & `GET /dlp_programs`)
- **December 24, 2026 Cutover Audit (No New Surprises Since Dec 19):** Directly checked `docs.kalshi.com/changelog` — the three December 24 entries remain unchanged (`Overlapping order submissions can return order_in_progress`, `RFQ detail reads require the same access as list requests`, and `Order amendments require both quantity and price`). Our stack is already audited/compliant across all three (`retry=False` on order creation, passive SBE RFQ ingestion, and `d4d3873` `count + price` lease amendments with `4,685` live renewals).
- **Public DLP Programs Check (`GET /dlp_programs`):** Directly verified HTTP 200 `{"bidding_periods":[],"incentivized_series":[]}` — still zero active DLP rounds or incentivized series. Continue monitoring for future DLP-crowded series.

### 2. Prediction-Market Ecosystem & Regulatory Context (Late Dec 2026)
- **Divergent Venue Incentive Models Under CFTC Scrutiny:** Following the CFTC's December 2026 customer-protection rulemaking on volume-tier rebates and Reg 40.11 event-contract guardrails, US venues are bifurcating between open resting-liquidity/DLP schedules (Kalshi), holding-based Incentive Coupons independent of fill outcome (ForecastEx via Interactive Brokers / Robinhood), and probability-weighted taker fees peaking near 50¢.
  - **Action (`monitored`):** Reinforces maintaining diversified, non-rebate-dependent alpha (late-day NWS ASOS weather anchoring + strictly zero-maker-fee execution) alongside LIP quoting.

### 3. Academic Microstructure: Optimal Binary Market Making (`arXiv:2607.17991`) & Competing-Risks Toxic Fills (`arXiv:2612.12087`)
- ***"Optimal Market Making in Prediction Markets"*** (Feil & Nendel, `arXiv:2607.17991`, directly verified on arXiv, July 2026): Formulates an HJB stochastic-control framework tailored to binary-settlement contracts via latent belief diffusion, explicitly separating *mark-to-market inventory risk* from *binary settlement risk*. Shows that belief-aware quote spacing and steeper inventory skewing as settlement approaches outperform myopic equity-style market making.
- ***"Adverse Selection and Fill Timing in Limit Orders: A Dynamic Competing-Risks Framework"*** (Cheung et al., `arXiv:2612.12087`, directly verified on arXiv, Dec 2026): Models limit-order fill timing and informed/toxic-fill arrival jointly as competing risks on live LOB streams rather than assuming static fill-return distributions.
- **Empirical Kalshi Adverse Selection (Bartlett & O'Hara, 2026, 41.6M Kalshi trades):** Documents that retail systematically overbets `YES` in contracts that predominantly settle `NO` (generating a structural NO-side behavioral surplus), while single-name contracts carry much sharper informed price impact than broad macro markets.
  - **Hypothesis / Action (`validated`):** Independently validates both our `54a397a` NO-only LIP opening rule (`1,196/1,196` live quotes) and our sub-second SBE Toxic-Flow Shield (`queue_drained` / `sweep_detected` / `family_contagion`); motivates keeping held-inventory unwind pricing aggressive as contracts approach resolution.

### 4. Practitioner Signals, 1,008-Market Weather Calibration, & Event-Wide Ladder Disagreement Gate (`7d53cce`)
- **Practitioner Signals (Kalshi Weather Cover / RFQ & Builder Blogs):** Builder writeups emphasize that large apparent model-vs-market divergences on weather ladders (`> 10–12¢`) usually reflect unmodeled local regime shifts or station/forecast lag rather than "free money", and that RFQ quoter populations remain sharply segmented with winning combo makers pricing within `~0.5¢` of `p_mid`.
- **Day 13 Multi-System Weather Calibration (`scripts/calibrate_weather_ensembles.py`, `1,008` settled markets / `151` city-days through `2026-12-19`):** Passing the 1,000-market threshold confirms every raw uncalibrated NWP/AI ensemble still trails Kalshi's Brier score sharply across all horizons (`day_ahead` `grand_ensemble` `0.14690` vs Kalshi **`0.07427`**, `n=766`; `morning` `0.13948` vs **`0.07677`**, `n=814`; `midday` `0.14782` vs **`0.06789`**, `n=902`; `ncep_aigefs025` `−3.71°F` to `−4.04°F` cold bias, Brier `0.199–0.205`). Live Engine 4 remains strictly on `9ed9eea` 5-min NWS ASOS late-day anchoring (`2/2` live post-`9ed9eea` settlements won: `KXHIGHCHI-26DEC17-B36.5` and `KXHIGHCHI-26DEC19-B42.5` `+$1.60`, `$0.00` fees).
- **Event-Wide Weather Ladder Disagreement Gate Shipped on Shadow & Demo (`7d53cce`, `implemented` — live stays off via `weather_max_ladder_disagreement = None`):** Added `WeatherEventReport.ladder_gap` (max `|fair_prob - mid|` over two-sided brackets in the event) logged to `sbe_weather_signals.ladder_gap` on shadow and enforced at `0.12` on demo (`259`-event replay through Dec 19: `257/259` `+1.83%` → `239/240` `+2.21%` ROI, blocking `1` of `2` losers `KXHIGHTSFO-26DEC14-T59` at `0.931` gap).



---

## 2026-12-21 (Day 14) — Settlement Manipulation (`arXiv:2606.31675v2`), Win-Martingale Adverse Selection (`arXiv:2607.17428v2`), Price-Reading Quoting (`arXiv:2508.20225v6`), 1,044-Market Weather Calibration, & Held-Inventory Family Cap (`e93e139`)

### 1. Kalshi API Changelog & Endpoint Verification (Directly Verified at `docs.kalshi.com/changelog` & `GET /dlp_programs`)
- **December 24, 2026 Cutover Audit (T-3 Days, Unchanged):** Directly verified `docs.kalshi.com/changelog` — no new entries since December 20; the three December 24 cutover items (`order_in_progress`, RFQ read-by-ID access, and `amend` requiring both `count` and `price`) remain exact and already compliant across our SBE/REST stack.
- **Public DLP Programs Check (`GET /dlp_programs`):** Directly verified HTTP 200 `{"bidding_periods":[],"incentivized_series":[]}` — still zero active DLP bidding periods or incentivized series. Continue daily monitoring ahead of future DLP launches.

### 2. Prediction-Market Ecosystem & Regulatory Context (Late Dec 2026)
- **CFTC Final Rule Amending Reg 40.11 + Appendix F & Proposed Customer-Protection Rule:** The December 2026 CFTC final rule establishes a 90-day federal review window for event contracts (with silent passage after 90 days) while the companion 226-page proposed rule tightens bonus/promotional guardrails and retail clearing oversight across CFTC-regulated DCMs (Kalshi, Polymarket US). Institutional dealers (e.g., Cantor Fitzgerald on Kalshi) continue increasing regulated order-book sophistication.
  - **Hypothesis / Action (`monitored`):** Institutionalization compresses naive resting LIP yield and sharpens adverse selection on news-sensitive single-name markets, reinforcing strict per-family concentration limits and non-subsidy-dependent alpha (late-day ASOS weather anchoring).

### 3. Academic Microstructure (Directly Verified on `export.arxiv.org`)
- ***"Settlement Manipulation in Prediction Markets"*** (David Dai, Ruizhe Jia, Shihao Yu, `arXiv:2606.31675v2`, updated Nov 24, 2026): Proves analytically that binary contracts settling on a tradable underlying asset price allow manipulators to transfer wealth from passive prediction-market LPs near settlement, underscoring the necessity of settlement-averaging and pin-risk exclusion windows.
  - **Hypothesis / Action (`validated`):** Independently validates Engine 3's discrete Brownian-bridge final-60s TWAP variance-collapse model and `crypto_pin_max_tau_s = 1800s` / `|z| < 2.0` no-pin filter.
- ***"Uniform-Loss Automated Market Making for Prediction Markets"*** (Ciamac C. Moallemi, Dan Robinson, Brian Zhu, `arXiv:2607.17428v2`, Jul 2026): Analyzes win-martingale dynamics in binary prediction markets, showing adverse-selection loss scales with instantaneous belief volatility (`p(1-p) * sigma^2`), concentrating LP toxicity in mid-probability and active-news contracts.
- ***"Optimal Quoting under Adverse Selection and Price Reading"*** (Alexander Barzykin, Philippe Bergault, Olivier Guéant, Malo Lemmel, `arXiv:2508.20225v6`, updated Aug 2026): Models optimal dealer RFQ and electronic quoting when informed takers read inventory skew from quotes.
  - **Hypothesis / Action (`implemented`):** Directly aligns with our real-money post-mortem fix (`e93e139`) counting held inventory (`net_positions`) inside `_lp_family_counts()` and capping live LIP to `1` market per correlated family (`LiveSBEConfig.lp_max_markets_per_family = 1`) so trending single-topic ladders cannot double-fill passive LP inventory.

### 4. Practitioner Ecosystem, 1,044-Market Weather Calibration, & Dec 20 Shadow Weather Results
- **Open-Source Kalshi MM Landscape (`nickbitzis/kalshi-maker`, `rodlaf/KalshiMarketMaker`, `Vitaliy-Pikalo/adverse-selection-lab`):** Practitioner repos and Reddit post-mortems converge on the exact failure mode we observed live: small-bankroll LIP bots that accumulate one-sided correlated inventory during news trends quickly surrender days of reward accrual to adverse selection unless strict per-family inventory caps and markout-aware quoting guard them.
- **Day 14 Multi-System Weather Calibration (`scripts/calibrate_weather_ensembles.py`, `1,044` settled markets through `2026-12-20`):** Every raw uncalibrated NWP/AI ensemble continues to trail Kalshi's Brier score sharply across all horizons (`day_ahead` `grand_ensemble` `0.14573` vs Kalshi **`0.07594`**, `n=799`; `morning` `0.13870` vs **`0.07791`**, `n=847`; `midday` `0.14638` vs **`0.06763`**, `n=937`; `ncep_aigefs025` `−3.67°F` to `−3.95°F` cold bias, Brier `0.196–0.201`). Meanwhile, Engine 4's late-day ASOS anchor (`9ed9eea`) went **`72/72` (`100%`) on Dec 20** settled shadow brackets (`1,722/1,730 = 99.5%`, `+2.23%` ROI), and post-`7d53cce` `ladder_gap` telemetry (`39,090` rows across `51` events) cleanly separates same-day `dead` brackets (`81.1% <= 0.12`, avg `0.0912`) from next-day `open` brackets (`3.8% <= 0.12`, avg `0.3140`).


---

## Day 15 — 2026-12-22

### 1. Kalshi API Changelog (T-2 Days to Dec 24 Cutover) & Direct Endpoint Verification
- **NEW `December 24, 2026` Cancel All Rate Limit (directly verified at `docs.kalshi.com/changelog.md`):** *"Predictions and Margin each allow one Cancel All request per minute per account."*
  - **Action (`implemented`):** Updated `KalshiClient.cancel_all()` (`src/pmbot/kalshi/client.py`) and `AsyncKalshiExecutor.cancel_all()` (`src/pmbot/kalshi/async_exec.py`) to `retry=False` with TDD tests so transient `429`/`5xx` errors never burst retries against the `1/min` account cap. SBE live/demo runners already avoid account-wide `cancel_all()`, relying on `batch_cancel_orders` and `order_group` deletion.
- **Verified `December 24, 2026` `409 order_in_progress` Handling (`implemented`):** Updated `KalshiBroker.place()` (`src/pmbot/execution/brokers.py`) to keep `409 order_in_progress` orders in `"submitting"` state for next-cycle `sync()` reconciliation rather than marking them `"rejected"` (matching Kalshi's official guidance). All 5 Dec 24 items (`1/min` Cancel All, `409 order_in_progress`, SBE v2 opt-in microsecond timestamps, RFQ detail `403`, REST amend requiring both `count` and `price`) are now verified compliant.
- **NEW `January 7, 2027` Margin Settlement Balance Entry (`monitoring`):** `balance_available_fp` and `settlement_balance_fp` on Margin `Get Settlement Balance` will include cash backing maintenance margin (N/A to Predictions).
- **Direct `GET /trade-api/v2/dlp_programs` Check:** HTTP `200`, `{"bidding_periods":[],"incentivized_series":[]}` (still empty).

### 2. Regulatory & Ecosystem Developments
- **U.S. House Passes S. 4035 ("DEATH BETS Act", Dec 21, 2026):** Following unanimous Senate passage in November, the House cleared S. 4035 by voice vote, amending the Commodity Exchange Act to statutorily bar CFTC-registered venues from listing contracts referencing terrorism, assassination, war, U.S. military operations, or resolving principally on human death (explicitly preserving sports contracts).
  - **Hypothesis / Action (`monitoring`):** Watch for potential delisting or early settlement restrictions on geopolitical/conflict-adjacent LIP series (e.g., maritime chokepoint markets) upon enactment; avoid holding multi-week illiquid LIP inventory in conflict-linked series.

### 3. Academic & Quant Microstructure Literature (Verified via `export.arxiv.org`)
- ***"Win Martingales and the Delayed Halftime Principle"*** (Julio Backhoff-Veraguas, Mathias Beiglböck, Gary Liu, Xin Zhang, `arXiv:2612.13313v1`, Dec 2026): Shows empirical prediction-market win martingales deviate systematically from Gaussian Bass martingales via delayed information resolution, reinforcing why late-horizon volatility spikes concentrate adverse selection near settlement.
- ***"A Portfolio Underwriting AMM for Tail Liquidity in Rare-Event Prediction Markets"*** (Weilin Li, Stefanos Chaliasos, Jiahua Xu, `arXiv:2611.41626v1`, Nov 2026): Analyzes collateral-lock inefficiency when underwriting low-probability tail outcomes, echoing why small-bankroll LIP quoting requires tight per-family inventory caps and fast unwinding.
- ***"Rigorous Uncertainty Quantification of Probabilistic AI Weather Forecasts with Conformal Prediction"*** (Anna Asch, Raphael Rossellini, Pedram Hassanzadeh, Rebecca Willett, `arXiv:2606.19642v1`, Jun 2026): Applies conformal prediction to recalibrate under-dispersed probabilistic AI weather ensembles.
  - **Hypothesis / Action (`queued`):** Directly targets our empirical under-dispersion (`ssRat = 0.26–0.62`, `cov80 = 0.35–0.60` vs 80% nominal across all 4 ensembles); once 30+ city-days per station accumulate, test station-level bias removal + conformal spread calibration against Kalshi's Brier (`0.068–0.079`).

### 4. Day 15 Weather Calibration (1,086 Markets) & Dec 20–21 `ladder_gap` Empirical Score
- **Multi-System Calibration (`scripts/calibrate_weather_ensembles.py --max-date 2026-12-21`, `1,086` settled markets):** All raw ensembles continue to trail Kalshi's Brier across every horizon (`day_ahead` `grand_ensemble` `0.14855` vs Kalshi **`0.07794`**, `n=840`; `morning` `0.14120` vs **`0.07900`**, `n=889`, `grand_consensus` `0.13514`; `midday` `0.14776` vs **`0.06788`**, `n=979`; `ncep_aigefs025` `−3.68°F` to `−3.95°F` cold bias).
- **First Settled `ladder_gap` Validation (Dec 20–21, `7d53cce`):** Scoring first-entry `is_favorite_maker` signals against settled Kalshi outcomes (`data/weather_settlement_cache.json`):
  - **`open` brackets with `ladder_gap <= 0.12`:** **`14/14` (`100.0%` WR, `+12.9%` ROI)** (`13/13` Dec 20 `+13.34%`, `1/1` Dec 21 `+7.53%`).
  - **`open` brackets with `ladder_gap > 0.12`:** **`36/42` (`85.7%` WR, `−5.7%` ROI)** — **all 6 `open` first-entry losses had `ladder_gap` `0.229–0.865`**, 100% caught by the `0.12` gate!
  - **`dead` brackets:** **`24/24` (`100.0%`, `+2.04%` ROI)** regardless of `ladder_gap` (`6/6` `<= 0.12`, `18/18` `> 0.12`), while Engine 4's late-day ASOS shadow went **`72/72` (`100.0%`) on Dec 21** (`1,824/1,832 = 99.6%`, `+2.30%` ROI cumulative).
  - **Hypothesis / Action (`validating`):** `max_ladder_disagreement = 0.12` strongly screens out bad `open` entries; gather 2–3 more settled days before deciding whether to exempt physically-`dead` brackets (`not has_sensor_anomaly`) from the event-level `ladder_gap` filter and whether to promote `0.12` into `LiveSBEConfig` if live resumes.

---

## Day 16 — 2026-12-23

### 1. Kalshi API Changelog (T-1 Day to Dec 24 Cutover) & Direct Endpoint Verification
- **NEW `December 24, 2026` Dedicated Read Endpoints (directly verified at `docs.kalshi.com/changelog.md` & `docs.kalshi.com/getting_started/api_environments.md`):** Kalshi launched dedicated read-only REST hosts (`https://external-api-read.kalshi.com/trade-api/v2` for Production and `https://external-api-read.demo.kalshi.co/trade-api/v2` for Demo) for **all REST `GET` requests** (both public market data and signed private reads: balances, positions, orders, fills, settlements). `POST`, `PUT`, and `DELETE` stay on the trading hosts (`external-api.kalshi.com` / `external-api.demo.kalshi.co`), paths and signatures are identical, `429` read retries must stay on the read host, and `GET` on trading hosts will be deprecated in coming weeks.
  - **Action (`implemented`):** Added `PROD_READ`, `DEMO_READ`, and `resolve_read_base_url()` in `src/pmbot/kalshi/client.py` and wired automatic `GET` routing to the dedicated read hosts in both `KalshiClient` (`src/pmbot/kalshi/client.py`) and `AsyncKalshiExecutor._read_request()` (`src/pmbot/kalshi/async_exec.py`), keeping custom/mock base URLs single-host and preserving all trading writes on `base_url`. Verified with TDD unit tests (`265/265` pytest) and live signed + public `200 OK` probes against both `external-api-read.kalshi.com` and `external-api-read.demo.kalshi.co`.
- **Other New `December 24` & `December 31, 2026` Changelog Items (directly audited):**
  - `Dec 24`: Cancel All also enforces a `50,000` cancels/sec account cap ("use as emergency ripcord"); unaccepted RFQs exceeding the Write bucket now return `403 rfq_cost_exceeds_limit` (was `429`); `409 DECREASE_POSITION_ONLY` adds a descriptive error message; SBE v2 FIX RFQ adds `yesSettlementValue` & `eventTicker` + bit 11 `MakerQuoteExecuted` (319) / `MakerBatchQuoteExecuted` (320).
  - `Dec 31`: `GET /portfolio/orders` & `GET /portfolio/orders/{order_id}` will omit / `404` newly created `post_only` orders that crossed on entry and immediately cancelled (`PostOnlyCrossCancel`). Audited `brokers.py` (`400` cross errors mark `"rejected"` immediately; orphaned `"submitting"` rows time out to `"rejected"` after 120s), `sbe.py` (already decodes code `9: "post_only_cross_cancel"`), and SBE runners (never poll `GET /portfolio/orders/{order_id}`) — already compliant.
- **MAJOR — `GET /trade-api/v2/dlp_programs` Populated for Q1 2027 (First Non-Empty Response):** Directly verified HTTP `200` with **`5` active Perpetuals `bidding_periods`** closing `2026-12-29T04:59:00Z` for `2027-01-01` to `2027-04-01` (`target_dlps: 6` each): Equity Index Perps Tier 1 (`KXUS500PERP`, `KXUSTECH100PERP`), Tier 2 (`KXUS2000PERP`), Metals Perps Tier 1 (`KXGOLDPERP`, `KXSILVERPERP`), Tier 2 (`KXPLATINUMPERP`, `KXPALLADIUMPERP`, `KXALUMINUMPERP`, `KXCOPPERPERP`). `incentivized_series` remains `[]`.

### 2. Regulatory & Ecosystem Context
- **S. 4035 ("DEATH BETS Act"):** Following Dec 21 House voice-vote passage, the bill awaits presidential signature; continue monitoring for geopolitical/conflict-adjacent LIP contract delisting or early-settlement notices.
- **Practitioner Signals (LIP Adverse Selection):** Practitioner analyses reinforce that Kalshi LIP payouts function as an adverse-selection subsidy that bleeds capital on scheduled-print / news-burst series unless paired with series-level toxicity screening and sub-second pull logic. Our own 19-day shadow Engine 1 attribution confirms this directly: just three bursty-print series (`KXRT`, `KXTRUTHSOCIAL`, `KXAPRPOTUS`) account for **`45/110` (`41%`) of all real shadow LIP fills** and **`28/57` (`49%`) of Toxic-Flow Shield saves**.

### 3. Academic & Quant Microstructure Literature
- ***"Adverse Selection in Prediction Markets: Evidence from Kalshi"*** (Robert Bartlett, SSRN `6615739`, Apr 2026): Analyzes 41.6M Kalshi trades, showing single-name event contracts carry sharply higher Kyle's λ informed price impact than broad macro contracts, partially offset by retail YES overbetting.
- ***"Skilled Liquidity Provision in Prediction Markets: Evidence from 150 Million Trades"*** (Yang, SSRN `6396698`, Jan 2026): Documents persistent skill heterogeneity among passive prediction-market liquidity providers driven by queue discipline and selective contract avoidance around information arrivals.
  - **Hypothesis / Action (`queued`):** Supports adding a configurable series-toxicity denylist / fill-cost multiplier for bursty-print LIP series (`KXRT`, `KXTRUTHSOCIAL`, `KXAPRPOTUS`) alongside our existing `lp_no_only=True` and `lp_max_markets_per_family=1` guards before any future live LIP resumption.

### 4. Day 16 Weather Calibration (1,116 Markets) & Complete 3-Day Dec 20–22 `ladder_gap` Score
- **Multi-System Calibration (`scripts/calibrate_weather_ensembles.py --max-date 2026-12-22`, `1,116` settled markets):** All raw uncalibrated NWP/AI ensembles continue to trail Kalshi's Brier across every horizon (`day_ahead` `grand_ensemble` `0.14843` vs Kalshi **`0.07787`**, `n=867`; `morning` `0.14235` vs **`0.07848`**, `n=919`, `grand_consensus` `0.13508`; `midday` `0.14851` vs **`0.06701`**, `n=1,009`; `ncep_aigefs025` `−3.57°F` to `−3.83°F` cold bias; `ssRat = 0.26–0.61`, `cov80 = 0.35–0.59`).
- **Complete 3-Day `ladder_gap` Empirical Score (`306/306` settled Dec 20–22 first-entry `is_favorite_maker` signals across all 17 cities, `0` unsettled):**
  - **`open` brackets (`n=258`):** **`ladder_gap <= 0.12` went `72/76` (`94.7%` WR, `+$4.56` on `$67.44` = `+6.76%` ROI)** — positive on every day (`Dec 20: 29/29` `+12.71%`, `Dec 21: 15/17` `+1.08%`, `Dec 22: 28/30` `+4.21%`) — versus **`ladder_gap > 0.12` `164/182` (`90.1%` WR, `−$3.05` on `$167.05` = `−1.83%` ROI)**, catching **`18/22` (`81.8%`) of all `open` losses** (`gap = 0.1323–0.9142`).
  - **`dead` brackets (`n=103`):** **`103/103` (`100.0%` WR, `+$2.06` on `$100.94` = `+2.04%` ROI)** regardless of `ladder_gap` (`27/27` `<= 0.12`, `76/76` `> 0.12`). Meanwhile, shadow Engine 4's late-day ASOS anchor went **`72/72` (`100.0%`) on Dec 22** (`1,924/1,934 = 99.5%`, `+2.21%` ROI cumulative).
  - **Hypothesis / Action (`validated`):** Applying `max_ladder_disagreement = 0.12` strictly to `open` brackets while exempting physically-`dead` brackets (`not has_sensor_anomaly`) avoids blocking `76/103` (`73.8%`) of `100%`-winning `dead` quotes and yields `175/179` (`97.8%`, `+$6.62` on `$168.38` = `+3.93%` ROI) over the 3-day sample; queued to implement on Demo/Shadow next and evaluate for `LiveSBEConfig` if/when live resumes.
