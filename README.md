# Clean Hourly Solana Paper Bot — cross-horizon momentum

[![bounty](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/chenqingxu1/clean-hourly-dec23-1224/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/chenqingxu1/clean-hourly-dec23-1224/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)

Bounty: https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413

Entry for the make.fun bounty "Clean Hourly Solana Paper Bot Benchmark
(Dec 23)": forward hourly SOL/USDC bars on the bars-replay/v1 protocol,
scored against buy-and-hold.

How `main.py` trades:

- Every bar it scores each symbol on 4/9/18/36-hour returns. The blend
  is weighted by cross-horizon agreement — horizons pointing the same
  way earn a premium, a split tape is discounted — plus a 5/21 EMA gap,
  all damped by 30-hour realised volatility.
- It holds the top three names with a positive score. Weights are
  volatility-scaled, not flat: calmer names and stronger scores get
  more, jumpy names get less, and no name passes the contest weight
  cap. If fewer than three names qualify, the per-name ceiling rises
  (still under the contest cap) so exposure is not stranded in cash
  while a clear trend is running.
- Regime filter: when the median symbol trends down or fewer than half
  the names are positive, total exposure is halved. When nothing scores
  positive the bot holds cash, which is how it can finish ahead of
  buy-and-hold in a falling window.
- Exits are checked every bar, rebalances every four. A held name
  leaves on a trailing stop anchored to its highest close since entry
  (widened for volatile names) or when its score breaks negative, then
  cools down for six bars before it can be bought again.
- Buys respect cash, the weight room left under the cap, and pool
  impact: an order that would pay over 150bp of impact is halved.
  Slippage allowance scales with the name's volatility.
- Deterministic and standard-library only: no clock, network,
  environment or randomness in the trading path, so two runs of the
  same bars produce identical orders.

Local check: `python3 main.py --selftest` runs 64 synthetic hourly bars
(40 warmup) through the real shim state, verifies ranking, top-3
selection, weight ceilings and regime halving, and writes
`output/entry.txt` plus `output/dossier.json`. It is a wiring and
logic check on invented prices, not a performance claim; the scored
window is forward and unknown at submission.

`vendor/makefun_bars.py` is the bars-replay/v1 Python shim, vendored as
its header instructs. License: MIT, see `LICENSE`.
