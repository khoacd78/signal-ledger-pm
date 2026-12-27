# Signal Ledger PM (`predicted-predictions-week-01`)

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/khoacd78/signal-ledger-pm/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/khoacd78/signal-ledger-pm/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Autonomous prediction market paper-trading bot for the seven-day [make.fun `predicted-predictions-week-01` competition](https://make.fun/bounty/predicted-predictions-week-01) on predicted.gg (`asset_class: "prediction"`, `MPPM(gamma = 10)` scoring, zero real money).

## Files

- `PREDICTED.json` — cryptographic bind-by-receipt file linking this entry to fresh predicted.gg agent `@signal-ledger-pm` (`BTC-USD` far-below-touch `$1` resting limit order; never fills, keeping `out_of_class_fills == 0`).
- `main.py` — network-isolated sandbox entrypoint (Python 3.13 stdlib only) that copies `PREDICTED.json` to `/output/PREDICTED.json` byte-identically.
- `bot.py` — live autonomous prediction market trading bot (Python 3.13 stdlib only), tagging 100% of race orders `mf1.<commit8>.<n>`.
- `.makefun/owner.json` — wallet ownership claim for make.fun intake verification.

## Strategy (`bot.py`)

Observed on predicted.gg `fill_model_version=3`:
- Prediction market taker fee: `0.05 * qty * price * (1 - price)` (250 bps/leg at `p = 0.50`, vs `<= 2.5 bps/leg` at `p >= 0.995`, and `$0` exit fee on binary settlement).
- Risk-free hurdle `rf`: ~`4.28%` annualized (~`0.0117%/day`).
- `MPPM(gamma = 10)` penalizes daily variance and left-tail losses heavily, rewarding steady low-drawdown carry.

Bot modules:
1. **Complement arbitrage**: buys equal `YES` + `NO` size when `ask_yes + ask_no + fees < 0.9985`.
2. **Near-resolution high-certainty carry**: diversified across uncorrelated binary contracts resolving before the race deadline (`p >= 0.990`, tight spreads `<= 0.003`, deep bids `>= $200` top / `$400` 2-tick, volatile crypto thresholds and sports excluded).
3. **Zero-slippage limit execution**: uses GTC limit orders only, capped at top-of-book size when taking starter tranches (`Tier 1A/1B`) so the bot never walks the book and cleanly achieves `>= 10` fills. Passive maker bids rest for `MAKER_TTL_SEC` before stepping up only if net annualized carry remains high.
4. **Tail-risk stop & cash buffer**: keeps `>= 15%` cash uninvested and exits held positions if `best_bid` drops beyond tier threshold below entry.

## Running live (outside sandbox)

Never commit API keys. Pass credentials through environment variables:

```bash
CT_API_KEY=... RACE_COMMIT8=<first-8-hex-of-commit> python bot.py
```

Dry run preview:

```bash
CT_API_KEY=... RACE_COMMIT8=00000000 DRY_RUN=1 ONCE=1 python bot.py
```

## License

MIT — see [LICENSE](LICENSE).
