# claude-fund-pm — Polymarket 5-minute BTC/ETH Up/Down

Research → paper → gated live → post-trade for the **spot-vs-Polymarket lag** idea on the international
polymarket.com 5-minute "Bitcoin/Ethereum Up or Down" markets. Same architecture as the one-person-fund paper
(research plane vs execution plane, validation gates, deflated Sharpe, deterministic risk check, operator-signed
promotion), adapted to a venue where a decision lives for 5 minutes.

> **Read this first.** Third-party evidence I found (a two-week study) reports **no measurable pre-fee edge** in these
> markets, and the taker fee at p≈0.5 is roughly **2.5–3.5 % of notional** (rate 0.05–0.07 depending on which doc you
> believe). Since mid-Aug 2026 the strike *and* settlement are 60-second TWAPs of the Chainlink price, which
> removes last-seconds sniping. **Expect the gates to reject.** This repo is a rigorous way to find out, cheaply, whether
> you have an edge — not an edge. Nothing here has been run against the real Polymarket, Coinbase or Binance (see
> "What was verified").

## How it works

```
 Coinbase+Binance spot ─┐                       ┌─ replay  (recorded JSONL, deterministic)
 Polymarket Gamma (meta,│─► events ─► Engine ───┼─ paper   (live feeds, SimExchange, no keys)
   fees, resolution)    │   (one schema)   │    └─ live    (live feeds, PolymarketExchange, gated)
 Polymarket CLOB WS ────┘                  ▼
                              strategy.decide ─► risk.check (pure, deterministic) ─► Exchange.place
                                                                                   (FAK, price-capped)
```
* **Model** (`pm/model.py`): strike K and settlement are 60 s TWAPs, so P(Up) is *not* Φ(spot−strike). Driftless
  Brownian motion gives closed forms: before the window `TWAP ~ N(S, σ²(τ−2W/3))`; inside it the already-observed
  integral is fixed and the rest has sd `σ r^1.5 /(√3 W)`. A basis term (bps, quadrature) covers proxy-vs-Chainlink
  error. Validated against Monte Carlo in `tests/test_core.py`.
* **Strategy** (`pm/strategy.py`): for each side, edge = p − ask − fee/share − margin. Take it if ≥ `min_edge`, price in
  [`min_entry_px`, `max_entry_px`], depth and min-size OK; fractional Kelly, clamped to the stake cap. One entry per
  market, held to resolution.
* **Fills in simulation** (`pm/exchange.py`): decided at t, executed at t + `latency_ms` + the market's taker delay,
  against the book *as it stood then*, walking levels ≤ limit, fee from the **recorded** schedule. `Engine.on_event`
  polls fills before applying each event, so replay cannot look ahead (and raises on out-of-order time).
* **Risk** (`pm/risk.py`): pure function, Hypothesis-tested. Stake, open exposure, daily loss/stake, per-market count,
  edge, time-to-expiry, spread, depth, spot/book staleness, cash, wallet cap, KILL file, halt flags, non-finite input.
* **Gates** (`pm/gates.py`), all on stressed P&L (2× fees + 1 tick): causality · ≥100 trades over ≥14 days · stressed
  P&L > 0 · last-30 % Sharpe ≥ 0.5 · 5/6 windows profitable · t > 3 · deflated Sharpe ≥ 0.95 (N = distinct config hashes in
  a hash-chained registry) · basis risk (our TWAP outcome vs the official one) ≤ 5 % over ≥100 markets.
  Brier score of the model vs the market mid is reported alongside.
* **Approval** (`pm/approval.py`): operator signs (EIP-191) a payload binding config hash, wallet, USD cap, expiry and
  the exact gate report. The trading box only holds the operator *address*. Any config change invalidates it.
* **Live** (`pm/live.py`): official `polymarket-client` SDK. FAK market orders with `max_price` (nothing rests on the
  book). Preflight refuses on: KILL, bad/expired approval, geoblock, closed-only, empty wallet, wallet holding more
  than cap×1.05. While running: geoblock/closed-only re-check every 30 s (fail closed), reconcile every 5 min, demotion
  rules (drawdown, loss streak) → KILL. **Geoblock is honoured, never evaded.** Check the current terms and your
  jurisdiction yourself; I did not verify that you may trade there.
* **Post-trade** (`pm/post.py`): append-only ledger, trade reconstruction, settlement P&L, reconcile (pUSD cash and
  positions vs the ledger), CSV/report, calibration, basis rate. Venue pays out only on redeem: either `auto_redeem = true`
  (untested path) or redeem in the UI and run `pm payout`.

## Install

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
pytest -q                          # 39 tests
python scripts/e2e.py --days 15    # ~90 s, synthetic world, no network
```

## Use

```bash
# 0. sanity-check the parsers against the real service (first thing to do; untested by me)
python -m pm discover

# 1. record for >= 3 weeks (leave running; reconnects itself). Needs no keys.
python -m pm record --data data

# 2. replay (deterministic), then the gates. Each distinct config hash you evaluate raises N.
python -m pm replay --data data --out runs/a1
python -m pm gates  --run runs/a1                 # exit 0 = PASS, 2 = FAIL
python -m pm report --out runs/a1 --csv runs/a1/trades.csv

# 3. paper on live feeds (simulated fills, also records the data)
python -m pm paper --out runs/paper-1 --record data

# 4. promotion (only after a PASS and a clean paper period)
python -m pm approval-request --run runs/a1 --wallet 0xYourTradingWallet --cap 100 --days 7 > req.json
#    on the OPERATOR machine:   FUND_OPERATOR_KEY=... python scripts/sign_approval.py req.json > state/approval.json
export FUND_OPERATOR_ADDRESS=0x...  POLY_WALLET=0xYourTradingWallet  POLY_PRIVATE_KEY=...   # env only, never in the repo
python -m pm live --run runs/a1 --approval state/approval.json --out state/live

# 5. operations
python -m pm report --out state/live ; python -m pm reconcile --out state/live
python -m pm kill      # stop entries now;  `pm unkill` after you've understood why
python -m pm payout --out state/live --slug <slug> --amount <usd>   # record a manual redemption
```
`schedule.cron` documents nightly gates, hourly reports and 10-minute reconciles (not installed anywhere).

**First live run:** cap ≤ 25 USD, fund the wallet to exactly the cap, watch every order, compare each ledger fill to the
UI, run `pm reconcile` by hand. Expect surprises in the parts I could not test (below).

## Configuration (`config/fund.toml`)
`[model]` TWAP window, vol half-life, `vol_mult`, `basis_bps` · `[strategy]` edge/margin, open/close skips, price bounds,
slippage ticks, Kelly · `[risk]` all limits · `[sim]` bankroll, latency, stress · `[live]` cap, tolerances, URLs, `auto_redeem` ·
`[demote]` drawdown/loss-streak KILL. The config hash covers `[assets] [model] [strategy] [risk]`.

## What was verified (and what was not)

| Verified here (39 tests + e2e, all synthetic) | Not verified — treat as untrusted |
|---|---|
| TWAP model vs Monte Carlo; fee formula; book walking | **Everything against the real services**: the sandbox cannot reach Polymarket/Coinbase/Binance |
| Risk check (Hypothesis properties, non-finite inputs) | Gamma/WS/CLOB payload shapes (parsers follow docs I read through a summariser; they raise `SchemaError`, never guess) |
| Replay causality; disk replay == streaming replay | Fee rate: sources conflict (0.05 vs 0.07). The code reads the per-market schedule and refuses if absent |
| Gates (each can fail alone), registry tamper detection | Whether fees are charged in USDC or shares; pUSD = 6 decimals; taker delay values |
| Approval sign/verify, tamper, expiry, cap, wrong signer | SDK behaviour: only **call signatures** are checked (stubs bound to the real SDK's `inspect.signature`) |
| Live session on a FakeExchange: preflight refusals, geoblock pause/resume, reconcile break → KILL, P&L = venue balance to 1e-6 | `redeem_positions` semantics (credit is measured from the balance instead) |
| Claude Code guard hook | Chainlink-vs-exchange basis (measured by the basis gate once you have real data); queue position (sim assumes you take displayed size) |

Synthetic findings worth knowing (they are about the machinery, not about Polymarket):
* Efficient maker → 0 trades. Planted 8 s lag over 15 days → profitable but **t = 1.8 < 3** (1,154 trades): a ~4 % edge on
  binary payoffs needs thousands of trades to clear t > 3. 12 s lag → all eight gates pass. 3 s lag → fees eat it.
* `vol_mult = 1.25` in an *efficient* synthetic world bought longshots: 42 trades, −52 USD on 102 USD staked. An
  underconfident model loses to an honest market; hence `vol_mult = 1.0` and the 0.10–0.90 entry band.

## Known model limits
Driftless Gaussian (no jumps, no volatility clustering beyond an EWMA); proxy spot is Coinbase/Binance mids, not
Chainlink; strike estimated from the same proxy (override with a `strike` event if you source the official value);
book-walk fills ignore queue/market impact; one asset's trades are not independent of the other's (BTC/ETH correlated).

## Layout
`pm/` engine, model, strategy, risk, exchange, feeds, recorder, gates, approval, live, post, synth, cli · `config/fund.toml` ·
`tests/` · `scripts/e2e.py`, `scripts/sign_approval.py` · `.claude/` agents, skill, PreToolUse guard hook · `CLAUDE.md` · `schedule.cron`.
