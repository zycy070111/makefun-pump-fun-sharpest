# Strategy: beat cash first — high conviction, tiny size, profit guard

Paper trading only on make.fun's pumpfun-replay/v2 harness (10 SOL paper
capital, max 5 open positions, buys capped at 1% of a curve's real SOL
reserves, 2-slot latency). A paid place requires finishing above holding
cash (net PnL > 0 after fees), and the guardrail requires a round trip
of at least 0.01 SOL on at least 20 coins with max drawdown at most 50%.

## Why so selective

An earlier, looser momentum bot (0.05 SOL stakes, pyramiding, 34–52 coins
per 6 hours) lost about 0.35 SOL over the 24-hour dev window, roughly
-0.04 to -0.15 SOL per 6-hour slice; no momentum variant tried was
profitable on average. The toll is fees: ~0.95% protocol + 0.30% creator
on each side plus 0.000105 SOL per order, so a round trip needs about +3%
to break even. Since only beating cash pays, this bot minimises the toll:
few, small, high-conviction trades, and minimum-size filler only where
the guardrail forces trading.

## Core entries

For each curve the bot keeps a trailing 750-slot (~5 min) tape of trades
and prices from batch events. A core buy (0.02 SOL, at most 2 positions,
one entry per coin ever, at most 24 core buys) requires all of:

- age at least 150 slots since `CreateEvent`; real reserves 2.5–35 SOL;
- net inflow at least 1.6 SOL over the window and 0.35 SOL over the last
  180 slots, at least 11 buys from at least 8 distinct wallets;
- sell SOL at most 30% of buy SOL; largest buyer at most 40% of buy SOL
  (broad demand, not one wallet painting the tape);
- price up 6–30% over the window and at least 99% of the window high.

## Exits

Sold whole on the first of: -12% stop; 7% trailing stop once up 12%;
+60% take-profit; net flow over 180 slots below -0.15 SOL; 300-slot time
limit. Curve completion and the end-of-window flatten are the replay's.

## Guardrail filler and risk brakes

Filled distinct coins are paced against a schedule (2 + elapsed/2000,
capped at 21). Behind schedule, the bot scans all live tapes for the best
net inflow and takes a relaxed-signal trade at 0.011 SOL — just over the
0.01 SOL guardrail minimum — exiting at +6% / -10% / 210 slots. Filler
never scales. A loss brake stops core entries once equity is 0.07 SOL
below starting capital; once ahead by 0.04 SOL, core size halves so a
lead over cash is protected rather than gambled away.

## Local validation (own replay simulator, dev dataset)

Four independent 6-hour slices of the kit dev data, final parameters:

| slice | net PnL | distinct coins | max drawdown |
|---|---|---|---|
| 0–6 h | -0.0157 SOL | 22 | 0.16% |
| 6–12 h | -0.0076 SOL | 23 | 0.08% |
| 12–18 h | -0.0176 SOL | 22 | 0.18% |
| 18–24 h | -0.0033 SOL | 23 | 0.11% |

Mean -0.011 SOL per slice — still negative on dev data, honestly, but
about a seventh of the earlier bot's mean loss (-0.076 SOL), with the
20-coin guardrail met in every slice. The final is a fresh 6-hour draw;
near-cash preservation plus a few selective shots is the best available
route to finishing above cash.

## Determinism

No clock, environment, or randomness; iteration over insertion-ordered
dicts and sorted mints only, so identical hello/batch/orders input gives
identical replies byte for byte.
