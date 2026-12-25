# pmbot

An experiment: can an automated agent make money on [Kalshi](https://kalshi.com) prediction markets after fees? This is the harness that tests it, with go/no-go thresholds fixed before any result came in.

**Status (2026-12-04):** Two 7-day small real-money tests (`$100` subaccount) verified Kalshi Liquidity Incentive Program payouts (100% match to order-book estimates within 1¢, paid as withdrawable USD cash) while exposing that 5-minute REST polling and `<15¢` quotes bleed to adverse selection. Live is halted while the real-time Binary SBE WebSocket stack (`kalshi.predictions.sbe.v1`) and four quantitative engines run in shadow mode. Nothing here is financial advice.

## What it does

Five strategy modules share one risk discipline and Kalshi client layer:

1. **Liquidity rewards (`lp` + `sbe_shield`).** Kalshi pays a daily reward pool (`~$158,000/day` across `~8,500` markets as of Dec 2026) to orders resting near the top of the book. `lp` scores live books by the program's rules; `sbe_shield` upgrades quoting from 5-minute REST polling to sub-second Binary SBE WebSocket protection (queue-drain cancel, sweep-print pull, cross-family contagion pull, instant `share == 0` re-anchoring, and zero-margin closing offers on fills).
2. **Cross-category Combo / Parlay RFQ Maker (`engines/rfq_pricer.py`).** Decodes Kalshi's SBE `communications` RFQ stream (`RfqCreated`/`RfqDeleted`), filters strictly for independent distinct-event/distinct-game combos, prices exact Poisson-binomial probabilities (`allowed_leg_misses >= 0`), and generates maker-fee-adjusted two-sided RFQ quotes.
3. **CF Benchmarks 5 Hz Crypto VRP & 60s TWAP Pricer (`engines/crypto_pricer.py`).** Consumes Kalshi's free 5 Hz `cfbenchmarks_value_5hz` settlement oracle (`BRTI`, `ETHUSD_RTI`, `SOLUSD_RTI`), models Student-t binary fair value and final-60s Brownian-bridge TWAP variance collapse, and delta-cancels 0-fee passive quotes when spot moves.
4. **NOAA / ASOS Weather Ground-Truth Anchor (`engines/weather_anchor.py`).** Maps Kalshi `KXHIGH*` / `KXLOW*` markets to official NWS/ASOS stations (parsing METAR `RMK` remarks in Local Standard Time) to detect hard-bound `dead`/`locked` brackets and stale books.
5. **Forecast blend (`llm_blend`, paused).** Claude researches an event and blends a 5-model ensemble with a bias-corrected market price; paused after trailing market Brier in early forward scoring.

## Modes

| Mode | Orders | Money |
|---|---|---|
| `shadow` | Recorded only; fills inferred from the public trade tape | None |
| `demo` | Sent to Kalshi's demo exchange | Fake |
| `live` | Sent to Kalshi | Real |

`config/settings.yaml` is the paper setup. `config/demo.yaml` and `config/live.yaml` override it for the demo exchange and for a small real-money reward test; select one with `PMBOT_CONFIG=config/demo.yaml`.

## Setup

Needs Python 3.12+ and, for forecasts, the [`claude` CLI](https://claude.com/claude-code) signed in. Market data is public, so paper mode needs no Kalshi account.

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest            # 183 tests, no network
```

## Running it

```sh
pmbot cycle                 # one cycle
pmbot cycle --every 600     # loop, one cycle every 10 minutes
pmbot cycle --no-forecast   # reward quotes only; no model calls
pmbot sbe-shadow            # 24/7 Binary SBE multi-engine shadow lab & tape recorder
pmbot sbe-status            # summary of SBE shadow engines, shield saves, and latency
pmbot status                # cash, positions, resting orders, halts
pmbot score                 # forecasts vs the market, and the gate 0 verdict
pmbot lp                    # reward-strategy report
pmbot dashboard             # write data/dashboard.html: equity, positions, quotes, fills, rewards
pmbot dashboard-server      # run the live read-only web dashboard (plain-English tabs, live orders and payouts, 2s updates)
pmbot universe              # events the forecaster would consider
pmbot halt "reason"         # kill switch: cancel everything and stop; exits non-zero and says why if a cancel was not confirmed
pmbot resume
pmbot settings              # reward-strategy settings in force, and what was changed while running
pmbot set lp.max_markets_per_family 2 --why "reason"    # takes effect on the next cycle, no restart
pmbot unset lp.max_markets_per_family                   # back to the config file's value
pmbot pause KXAAAGAS --why "reason"                     # stop quoting a family of markets and pull its quotes
pmbot unpause KXAAAGAS
```

### Changing settings while a bot runs

The reward strategy's settings (`lp.*`) can be changed from the command line. The bot reads them at the top of every cycle, so a change needs no deploy and no restart; it is kept in that bot's ledger and written to its risk-event log with the reason. `scripts/control.sh <paper|demo|twin|live> ...` runs the same commands against the right bot (live over ssh), and the dashboard's Controls section shows what is quoted and held per family, what has been changed, and the commands.

Use it to try something quickly, usually on the twin first. Once a change has earned its place, put it in the config file and `unset` it. The hard limits (`lp.max_at_risk_per_quote`, `lp.capital_fraction`, and everything under `risk` and `trading`) are refused at run time: they are changed in the config file.

- `scripts/run_bot.sh` runs the paper loop, `scripts/run_bot.sh demo` the demo loop, and `scripts/run_bot.sh twin` a paper copy of the live bot at live size (`config/twin.yaml`). Both log to `logs/` and keep a Mac from idle-sleeping while they run.
- `scripts/dashboard.sh [paper|demo|twin|live]` builds the dashboard page and opens it. Kalshi's site does not show subaccounts, so this is the live account's portfolio screen.
- `scripts/check_consistency.py` compares the ledger with the exchange.
- `scripts/checkin.py` prints a JSON health summary of both loops.
- `scripts/gate1_demo_drill.py` runs seven execution drills against the demo exchange.
- `scripts/setup_subaccount.py` creates a Kalshi subaccount, funds it, and makes an API key restricted to it.
- `deploy/setup_server.sh` installs the live bot as a systemd service on an Ubuntu server; 1 GB of memory is enough (a cycle peaks at about 500 MB). It will not start without credentials.

Each forecast costs about $0.50 of Claude usage and takes about three minutes. `forecast.daily_cost_cap_usd` bounds the spend.

## Credentials for demo and live

Placing orders needs a Kalshi API key, kept outside the project:

```
~/.config/pmbot/demo/key_id            # the key ID, one line
~/.config/pmbot/demo/private_key.pem   # the private key Kalshi shows once
~/.config/pmbot/live/...               # same two files for production
```

Create demo keys at <https://demo.kalshi.co> (Account → API Keys). For live trading, use a key restricted to a dedicated subaccount and set `kalshi.subaccount`, so the bot can never touch more than that subaccount's balance; `scripts/setup_subaccount.py` does this.

## Layout

| Path | What it holds |
|---|---|
| `src/pmbot/kalshi/` | REST client, async V2 executor (`async_exec.py`), Binary SBE v1 codec (`sbe.py`), async WS stream (`ws.py`), and fee model |
| `src/pmbot/orderbook.py`, `recorder.py` | Integer-scaled L2 orderbook manager with sequence-gap detection and rotating compressed SBE tape recorder |
| `src/pmbot/sbe_shield.py`, `sbe_shadow.py` | 5-layer real-time toxic-flow shield, exact-second LIP accrual tracker, and 4-engine SBE shadow harness |
| `src/pmbot/web/` | Strictly read-only (`?mode=ro`) live web dashboard with 2s SSE updates: plain-English views of every engine, an Orders tab for what's live and what it pays, and the real-money account first |
| `src/pmbot/engines/` | Quantitative pricing engines: `rfq_pricer.py`, `crypto_pricer.py`, `weather_anchor.py` |
| `src/pmbot/catalog.py`, `universe.py` | Market ingestion and the forecast universe filter |
| `src/pmbot/llm/` | Claude CLI backend and the screen → research → ensemble pipeline |
| `src/pmbot/blend.py` | Calibration, market blend, edge and Kelly sizing |
| `src/pmbot/lp.py`, `lp_runner.py` | Reward scoring per Kalshi's program rules, quote selection and upkeep |
| `src/pmbot/execution/brokers.py` | Simulated broker and the real Kalshi broker |
| `src/pmbot/risk.py`, `portfolio.py`, `consistency.py` | Caps, drawdown halt, positions, ledger-vs-exchange self-check |
| `src/pmbot/score.py` | Brier scores, the information test, and gate checks |
| `config/gates.yaml` | Go/no-go thresholds, fixed before any result was seen |
| `research/` | One-off studies: trade-history sample, reward yields, pipeline trials |

Not in the repository: the ledgers (`data/`), logs, and downloaded Kalshi data (`research/out/`). The scripts in `research/` rebuild the data from Kalshi's public API; what they download is saved there and reused, until `lip_yield.py 100 --refresh` or `lp_scan.py --live` fetches it again.

## Docs

- [`docs/DESIGN.md`](docs/DESIGN.md): how the bot works and why.
- [`docs/FINDINGS.md`](docs/FINDINGS.md): what the data showed, including who made money on Kalshi in 2025–2026.
- [`docs/research/REPORT.md`](docs/research/REPORT.md): the background research that started the project, with source notes in `docs/research/notes/`.
