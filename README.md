# predicted-crypto-week-02

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/iamsettt1/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/iamsettt1/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

A live paper-trading bot for the predicted.gg crypto race: cross-sectional
mean-reversion (fade) across 9 Hyperliquid perpetuals (BTC, ETH, SOL, XRP,
DOGE, NEAR, AAVE, HYPE, ZEC).

Every 12 hours the bot scores each symbol by its volatility-normalized 24h
and 48h return (hourly closes from Kraken's public API, since predicted.gg
serves no market quotes), then longs the 4 biggest losers and shorts the 4
biggest winners at 20% of equity per leg (gross 1.6x, middle name flat).
The fade is deliberately low-variance: the race scores MPPM with gamma = 10,
which heavily penalizes volatility, so the book stays diversified and
roughly market-neutral instead of chasing momentum with leverage.

Risk rails, checked every tick before any rebalance:

- **Brake** — equity down 2% from its peak: flatten everything, cool down 12h.
- **Lock** — equity up 1.5% on the UTC day: flatten, cool down 12h, bank the day.
- **Final flatten** — all positions closed before the deadline reading.
- Per-order slicing (max 22% of equity notional), no duplicate resting
  orders, per-symbol degradation when a price feed fails (that symbol is
  excluded from ranking and its position left untouched), and every race
  order tagged `mf1.<commit8>.<n>` with a persisted, never-reused counter.
- **Truncated-response guard** — the venue occasionally returns a cut-off
  body (`IncompleteRead`). An unparseable truncated response is treated as
  outcome-unknown (status 0, retried with backoff on GETs), never as an
  empty book: positions count as flat only on an explicit empty items
  list, and empty positions that contradict the account's reported
  `crypto_perp` exposure abort the tick with no orders
  (`false-empty-guard`). If gross exposure drifts more than 0.35 from the
  1.6 target, the bot rebalances immediately instead of waiting for the
  12h schedule, and a sliced/unknown order keeps the rebalance due so the
  next tick continues the correction.

`main.py` is the offline sandbox entrypoint: it copies the bound
`PREDICTED.json` receipt to `/output/`. `bot.py` is the live bot (Python
standard library only, paper trading only).

## Run it

```sh
# Dry run: fetch Kraken prices, print the ranking and targets for $100k
# equity. No venue calls, no state written.
python3 bot.py --dry-run

# Live tick (run from cron every few minutes; one invocation = one tick):
CT_API_KEY=... RACE_COMMIT8=<commit8> python3 bot.py
```

Optional env: `BOT_STATE` (state file path, default `bot-state.json` beside
`bot.py`) and `PREDICTED_API_URL` (default `https://api.predicted.gg`).

Entered on [make.fun](https://make.fun/?ref=9j3w1sg2&utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards
