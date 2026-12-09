# Dip Rider — Pump.fun 6H Paper Sprint (acct_02 / muse005)

Paper-trading bot for make.fun's `pumpfun-replay` template (`pumpfun-forward-6h`,
ranked by net PnL). Entry point: `main.py` (Python 3.13, stdlib only).
The SDK shim in `vendor/makefun_bot.py` is the kit's `sdk/python/makefun_bot.py`,
copied byte for byte and not edited.

## Idea

A launch bursts, dumps, and sometimes comes back. This bot waits for the full
shape before buying:

1. the coin first runs up at least 30% over its create price;
2. then falls at least 40% from its running high;
3. then recovers at least 15% from the dip low while recent flow is positive
   (net SOL over the last 60 slots >= -1 SOL, at least 4 buys among the last
   6 trades) and the curve holds at least 1 SOL of real reserves.

Only then it buys a small probe (0.12 SOL, capped at 1% of real reserves per
reply). Winners are pyramided into strength — an add of 0.30 SOL on each
+15% price step while flow stays positive, up to 2.0 SOL per coin — and
ridden with a trailing stop (arms at +30%, exits on a 25% fall from peak).
Losers are cut on a 15% stop loss, a creator sell, staleness (3000 slots
without a trade) or a 3000-slot max hold. One entry per coin, no re-entry.

## Why this shape

Measured on the dev window (24 h, 2–3 Nov 2026, 1222 mints):

- Buying the opening tape loses (oracle EV −1%..−7% per trade): entries land
  after the first burst and pay the top. The same coins' first dips are the
  entry instead (oracle dip 50%/recovery 20%: +9.1% mean per trade).
- The 92 coins with ≥300 trades peak +100..800% from their 6th trade but
  crash 70–93% along the way, so a tight stop kills the ride: the stop here
  is wide and the trail does the work.
- The three pilots all lose on dev (momentum −9.39 SOL, reversion −4.02,
  sniper −0.49); the sniper's 15% take-profit and 10-slot hold exit before
  the run, and 22 of 35 completing coins finish in the same slot they are
  created (uncatchable by any bot — orders fill at slot+2).

Parameters were picked in the middle of a flat, profitable region, not at
the single best cell: dip 0.4/recovery 0.15, stop 0.15, trail 0.25,
maxStake 2.0 SOL. Neighbouring cells (dip 0.4–0.5, recovery 0.15–0.2,
stop 0.15–0.25, trail 0.25–0.35, maxStake 0.8–2.0) all score +2.4..+5.1 SOL.

## Dev results (`grade-local`, process driver, two executions)

- Net PnL **+5.948 SOL** (return +59.5%), 90% interval +0.32..+13.22 SOL
- 267 fills over 106 coins, 106 round trips, win rate 17%, max drawdown 0.116
- 0 rejected, 6 failed tx; fees 0.632 SOL curve + 0.029 SOL tx
- Net PnL at 2x fees: **+5.227 SOL**
- Guardrails met: 106 coins hold a round trip ≥ 0.01 SOL, drawdown ok
- L1 regrade reproduced byte for byte
  (`action_log_sha256 0437a30c1407a67329ec1ba431ca5602f38f4ecf363edb0159daec7e963e683b`)

Honest caveat: 3 coins made 87% of the gains; without them net PnL is
−0.32 SOL. The edge is lumpy by nature — the final window (6 h, ~300
launches) may hold fewer big second legs. The halves split shows the same:
first half +0.10 SOL, second half +5.68 SOL. The stress gate FAILS:
20 resampled copies give median −0.77 SOL, p10 −1.35, p90 +0.71, and
16 of 20 copies lost money (dev score above 20 of 20 copies). The
concentration is structural, not a tuning artifact: re-entry on later
dips, partial take-profit, dev-sell size thresholds, tighter stops and
smaller probes were all tried in the simulator and none of them turned
the ex-top-3 base rate positive. What the bot offers for the final
window is a legitimate shot at 0–2 second-leg runners (twin-sprint
winner: +1.23 SOL final from dev +7.28) against a small bleed when
none appear — not a strategy whose typical resampled window wins.

## Determinism

Integer lamports throughout (no float money), no clock, no randomness, no
I/O or network in the strategy, iteration only over insertion-ordered dicts.
Prices are float ratios used only for comparisons. Two graded runs give
byte-identical action logs.
