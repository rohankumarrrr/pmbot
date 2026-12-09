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
  - *Status:* `queued` (wire directly into SBE Demo Execution Gate).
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
  - *Status:* `queued` (private SBE `fills`/`orders` in Demo Execution Gate).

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
  - *Status:* `queued` (shadow logger + bias-calibration table in Engine 4).
