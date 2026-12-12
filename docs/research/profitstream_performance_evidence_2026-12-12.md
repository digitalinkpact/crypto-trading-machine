# ProfitStream Performance Evidence - 2026-12-12

## Historical Ledger

The immutable verified production backup contained 643 live `closed_trades`
rows from 2026-06-13 through 2026-10-30. Their recorded `pnl` totaled about
-159.52 USDT. These are exit rows, not independent positions: partial exits
may contribute several rows. Fee provenance was `actual` for 26 rows, `mixed`
for 80, `modeled` for 287, and `modeled_corrected_backfill` for 250. Therefore
the aggregate is not an independently verified exchange-fill performance result.

Selected exit-row sums were approximately -173.42 USDT for stop-loss rows,
-56.10 USDT for stale-dead-money rows, and +85.73 USDT for trailing-stop rows.
These are associations, not proof of the cause of losses. Historical stop,
fill, fee, spread and ownership evidence needs reconciliation before attribution.

## Fixed-Configuration Replay

The local run used the existing `scripts.backtest_live_gate_stack` closed-daily
candle approximation, 25 static symbols, public Binance.US data, no credentials,
and the unchanged `LIVE config` variant. The evaluated dates were 2025-06-20
through 2026-12-11, with the out-of-sample segment beginning 2026-07-03.
Assumed fees and slippage were each 0.15% per side.

| Segment | Trades | Win rate | Mean trade return | 95% bootstrap interval |
|---|---:|---:|---:|---:|
| In sample | 10 | 10% | -6.22% | -7.95% to -4.16% |
| Out of sample | 8 | 62% | +0.75% | -3.75% to +5.15% |

The replay counted 155 threshold-qualified setups: 53 blocked by entry
confirmation, 47 by the market gate, 17 by the strong-bull gate, 20 by breadth,
and 18 simulated entries. These are model observations, not live order counts.

## Limitations

Eight out-of-sample trades cannot establish profitability. This approximation
does not model the full ML, news, funding, correlation or order-book gates,
historical spread, dynamic point-in-time universe selection, actual fills, or
intrabar order sequencing. The static universe can introduce survivorship bias;
trades initiated before the split can exit after it. Assumed slippage is not a
measured historical spread. No strategy settings were changed on this evidence.

Before a profitability decision, reconcile historical fills and commission
assets, obtain point-in-time market and universe data, and run a separately
specified walk-forward evaluation with realistic costs and sufficient samples.