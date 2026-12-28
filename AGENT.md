# AGENT.md — predicted-crypto-week-02 entry notes

- `main.py` — sandbox entrypoint, stdlib only, offline. Copies
  `PREDICTED.json` (beside it, else `/bot/PREDICTED.json`) to
  `/output/PREDICTED.json` when `/output` exists, else `./output/`.
  Atomic via temp sibling + rename. No network, no secrets.
- `bot.py` — live paper bot, stdlib only (`urllib`), one tick per run.
  Cross-sectional fade on 9 Hyperliquid perps: vol-normalized 24h+48h
  scores from Kraken hourly OHLC, long bottom 4 / short top 4 at 20%
  equity per leg (gross 1.6), rebalance every 12h or when flat.
- Risk rails run before rebalancing: final flatten at
  2027-01-04T21:40:00Z, brake at -2% from peak, lock at +1.5% UTC day,
  each flatten + 12h cooldown (BRAKE/LOCK printed once per UTC day).
- Orders: market, `asset_class: "crypto"`, tagged `mf1.<commit8>.<n>`
  with the counter persisted before each POST and never reused; single
  orders sliced to <=22% equity notional (halved per symbol on cap/volume
  rejections, floor 0.25); open-order check before placing; async status
  polled ~20s; 429 stops the tick; POSTs never blind-retried.
- A symbol whose Kraken pair fails is excluded from ranking and its
  position left untouched; fewer than 7 priced symbols skips the
  rebalance (brake/lock/final checks still run from account/positions).
- Env: `CT_API_KEY` + `RACE_COMMIT8` for live ticks, optional
  `BOT_STATE`, `PREDICTED_API_URL`. `--dry-run` needs no key: prints the
  ranking/targets at $100k equity, no venue calls, no state write.
- Paper trading only. Never embed secrets in this repo.
