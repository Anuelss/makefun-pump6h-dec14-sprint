# Pump 6H Dec 14 Sprint Bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Anuelss/makefun-pump6h-dec14-sprint/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Anuelss/makefun-pump6h-dec14-sprint/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic paper-trading bot for the make.fun
[Pump.fun 6H Paper Sprint (Dec 14)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
bounty on [make.fun](https://make.fun). Paper money only — no real funds,
no wallet connection, no trading signatures.

## Strategy

Two lanes, pure Python stdlib (`main.py` plus the vendored make.fun bot shim):

- **Quality lane** — buys only after strangers confirm a fresh curve:
  several distinct recent buyers, buy-heavy flow, real reserves already in
  the curve, price up from its first print but not yet vertical. Sized up
  to 0.06 SOL, capped by the harness size cap.
- **Probe lane** — tiny 0.012 SOL round trips, taken only when the
  completed-plus-open count falls behind a slot-paced target, so the
  20-coin / 0.01 SOL guardrail is met inside a six-hour window without
  spraying fees.

Exits are mechanical: take-profit, stop-loss, trailing stop, stall and
sell-flow exits, creator-sold exit, and a hard max-hold so position slots
keep recycling. A drawdown brake stops new entries if equity falls 12%
below the starting paper capital. The bot reads no clock, network, or
randomness, so both graded executions produce identical orders.

## Run

The grader runs `python3 -P -s main.py`; it speaks the
`agent-fun/replay/v2` hello/batch/orders protocol on stdin/stdout.
