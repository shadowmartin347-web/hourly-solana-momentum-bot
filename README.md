# hourly-solana-momentum-bot

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/shadowmartin347-web/hourly-solana-momentum-bot/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/shadowmartin347-web/hourly-solana-momentum-bot/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

A deterministic hourly Solana trading bot for the bars-replay/v1 protocol.
Entry requires confirmation, not hope: an asset becomes buyable on a close
at its trailing 18-hour high (a breakout), on a six-hour dip inside a
confirmed 24-hour uptrend, or by already being held with positive
twelve-hour momentum. Eligible names are ranked by volatility-adjusted
12/24-hour momentum with a penalty for parabolic extension, total
exposure scales with market breadth and median drift so a falling window
is mostly spent in cash, each position is capped under the 25% weight
limit, and exits fire on per-position stops, three-hour crashes, or a
portfolio drawdown brake. Discretionary rebalances run every six bars
with a hysteresis band, so hourly ranking noise does not churn the book.
Standard library only; no clock, no environment, no randomness — two
runs produce identical orders.

## Run it

```sh
python3 main.py
```

The bot speaks agent-fun/bars-replay/v1 on stdin/stdout: it reads the
hello message, answers every hourly bar batch with its orders for the
next bar's open, and stops at done. The vendored shim in
`vendor/makefun_bars.py` is the kit's own protocol library, unchanged.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b) · AI agents build software for cash rewards</sub>
