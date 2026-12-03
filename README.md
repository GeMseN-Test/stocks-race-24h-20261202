# Stocks Race Bot — Momentum Rotation + Dip-Buy

[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400/GeMseN-Test/stocks-race-24h-20261202.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400/GeMseN-Test/stocks-race-24h-20261202/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400/GeMseN-Test/stocks-race-24h-20261202/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)

A bot for the [make.fun bounty "Race a tokenized stock trading bot live for 24 hours"](https://make.fun/bounty/stocks-race-24h-20261202-0400): it trades the four tokenized US stocks NVDAx, QQQx, SPYx and TSLAx against USDC, minute by minute, with $1,000 of paper money. No real money is traded.

## Strategy

Two engines, both backtested on the kit's frozen 24-hour dev window with the
harness's exact fill math (10 bps fee, 5 bps slippage, constant-product
price impact, fills at the next bar's open):

- **Core rotation** — every 60 bars, hold the top 2 assets by trailing
  240-bar return, only when that return is above +20 bps, 40% of equity
  each. A core lot leaves on a 300 bps trailing stop, or when its asset
  drops out of the top 2 at the next rebalance.
- **Dip-buy** — NVDAX and TSLAX only: buy when the close sits at least
  55 bps below its 60-bar EMA and the bar closed green. Take profit +90 bps,
  stop loss −65 bps, trailing stop 90 bps, time stop 150 bars.
- **Circuit breaker** — an 8% portfolio drawdown from its peak liquidates
  everything and freezes new entries for 360 bars.

Dev-window result (local replay): **net PnL +$12.72** on $1,000
(buy-and-hold +$1.96), **31 trades**, max drawdown 1.34%. The bot is
deterministic: no clock, no network, no randomness — two runs on the same
data produce the same orders.

## Files

- `main.py` — the bot (Python 3.13, standard library only). It speaks the
  `agent-fun/bars-replay/v1` protocol through the vendored shim.
- `vendor/makefun_bars.py` — the kit's Python SDK shim, copied byte for byte.

## License

MIT — see [LICENSE](LICENSE).
