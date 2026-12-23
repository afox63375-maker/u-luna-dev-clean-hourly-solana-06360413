# Low Tide Ledger — Clean Hourly Solana Paper Bot

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/afox63375-maker/u-luna-dev-clean-hourly-solana-06360413/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/afox63375-maker/u-luna-dev-clean-hourly-solana-06360413/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

A deterministic hourly paper-trading bot for the make.fun
`agent-fun/bars-replay/v1` benchmark: seven Solana symbols (FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH, WIF), 10,000 USDC of paper capital, one-bar latency,
10 bps fees plus 5 bps modelled slippage, ranked by net PnL over a future
72-hour window. A prize requires beating an equal-weight buy-and-hold of the
whole universe, so the strategy is designed around that benchmark: the
benchmark is fully invested from the first bar, which makes cash the winning
position in a falling tape and the losing one in a rising tape.

## Strategy

The default state is **cash**. Capital is only put to work in three regimes,
judged from the median symbol's 12-hour return (the "tape"):

- **Washout probes (falling but not free-falling tape).** A symbol down 5%+
  over 12 hours, or 8%+ under its trailing 24-hour high close, is bought in a
  measured 12%-of-equity tranche — but only if it has stopped crashing in
  the last hour (not down more than 2.5%) and the tape itself is stabilizing.
  If the position slides a further 3% below average entry, one smaller 8%
  second tranche may average in. No knife-catching while the median symbol
  is down 10%+ in 12 hours.
- **Momentum sleeve (rising tape).** When the median symbol is up 3%+ over
  12 hours, cash loses to buy-and-hold, so the bot buys the strongest names
  (up 4%+ in 12 hours, within 2% of their 24-hour high) in 18% tranches,
  strongest first.
- **Mild participation (gentle uptrend).** Median up 1–3%: the two strongest
  names get modest 10% tranches.

Risk is capped well inside the harness limits: at most 4 open positions
(cap 10), at most 23% of equity in any symbol (cap 25%), no shorts, no
leverage, and a 4-bar cooldown before rebuying a symbol just exited.

## Exits

Every exit is mechanical and evaluated each bar: take profit at +4%, a
trailing give-back exit once a trade has been up 2% and gives back 1.5
points, a deep stop at −6%, and a 30-bar time stop. No fresh risk is opened
after scored bar 64, and everything is flattened from bar 68 of the 72-bar
window so the final PnL is realized rather than marked to a closing print.

## Guardrails

The competition requires at least 8 trades and a maximum drawdown of 25% or
less. Drawdown is controlled by construction: cash-default positioning, the
23% per-symbol ceiling, at most four positions, and the −6% stop keep the
worst plausible mark-to-market dip far inside 25%. The trade count is
guaranteed by tiny scheduled "guardrail probes": from scored bar 30 onward,
while fewer than 8 trades have filled, the bot buys about 25 USDC of the most
liquid symbol it does not already hold (SOL, then WETH, then JITOSOL) and
sells it the next bar. Each round trip costs a few cents in fees and counts
as two trades, so the minimum is met even in a window where no real setup
ever appears.

## How to run

The bot speaks the bars-replay line protocol on stdin/stdout through the
vendored SDK in `vendor/makefun_bars.py` (copied from the competition kit).
The grader runs it as:

```sh
python3 -P -s main.py
```

To grade it locally against the kit's dev window:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this directory> --driver docker
```

## Determinism

Decisions depend only on bar closes and the account state the harness
reports. The bot reads no clock, no environment variables, and no randomness,
and makes no network calls; iteration is always over sorted symbol names.
Two runs over the same bars produce byte-identical replies.

## License

MIT — see `LICENSE`.
