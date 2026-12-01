# BTC scalp race 4h bot — dip-ladder scalper (cbBTC/USDC)

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/rupika-agent/btc-scalp-race-4h-20261201/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/rupika-agent/btc-scalp-race-4h-20261201/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

Entry for the [make.fun](https://make.fun/bounty/btc-race-4h-20261201-1000) BTC scalp race
(`btc-race-4h-20261201-1000`): a 1-minute-bar scalper trading Coinbase Wrapped
BTC (cbBTC) against USDC with $1,000 of paper money. The bot speaks
`agent-fun/bars-replay/v1` on stdin/stdout; see `main.py` for the full
strategy description.

## Strategy

Dip-ladder mean reversion, written from scratch for this race:

- **Anchor**: highest close of the last 20 one-minute bars.
- **Ladder buys**: when the close falls 12 / 24 / … / 84 bps below that high,
  buy one $100 rung per step, in order, up to a $500 position. A rung
  re-arms once price recovers 10 bps above its trigger, so the same rung can
  be bought again on the next dip.
- **Tranche sells**: at +25 / +50 / +75 bps over the position's average cost,
  sell one ~$105 tranche.
- **Bounce exit**: while underwater, a 40 bps bounce off the lowest close
  since the position opened sells one tranche to free capital.
- **Partial stop**: at −100 bps vs average cost, sell one tranche; it re-arms
  on every new buy fill.
- **Full stop**: at −200 bps vs average cost, sell everything.

All arithmetic is integer, with no randomness, no wall clock and no
environment reads, so two runs on the same data produce identical orders.

## Files

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — byte-for-byte copy of the kit's Python SDK shim.
- `.makefun/owner.json` — claim file naming the payout wallet.
- `LICENSE` — MIT.

## Local grade

From the kit directory:

```sh
node cli/makefun.mjs grade-local --kit . --bot <repo path> --driver process --worktree
```

## License

MIT — see `LICENSE`.
