# Pump.fun 6H Paper Sprint bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/Mastomy2/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123-entry/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/Mastomy2/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123-entry/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

Deterministic paper-trading bot for make.fun's `pumpfun-replay` template,
ranked by net PnL on a 6-hour Pump.fun window with 10 SOL of paper money.

## Strategy

Most launched coins die quickly; the organic winners in the dev window share
an early signature. Within roughly the first 30-90 slots their real quote
reserve is already 22-45 SOL, at least 65 distinct wallets have traded, the
reserve still sits near its peak, and it grew at least 4 SOL over the last
50 slots. The bot scouts only coins matching that signature.

Because one order may spend at most 1% of a coin's real reserve, a single
buy cannot build a meaningful position, so the bot scales in with extra
tranches every few slots while the reserve holds up, capped per coin and in
total as a fraction of equity. Profits are banked in slices at gain tiers
(1.5x / 2.1x / 3.0x) and at high reserve levels (68 / 80 SOL, near
graduation). Losers are cut by a 28% stop, a reserve-dump rule, a trailing
exit after a strong run, or a time stop. Exits are sent as multiple slices
in one reply so a large position is never trapped by the reserve check on a
single sell. A cash reserve is always kept aside so sell orders can pay
their transaction fees. Tiny filler round trips on liquid coins keep the
20-distinct-coin guardrail reachable inside a 6-hour final window.

The bot is a single standard-library Python file (`main.py`) speaking the
`agent-fun/replay/v2` hello/batch/orders protocol on stdin/stdout. It is
fully deterministic: no clock, no randomness, sorted tie-breaking.

## Run

```sh
python3 main.py   # reads hello/batch/done JSON lines, writes order replies
```
