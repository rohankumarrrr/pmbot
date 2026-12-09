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
