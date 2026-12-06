---
name: strathive
description: Use the local StratHive CLI for strategy runs and versions, trade instructions and fills, supervision and reviews, broker reconciliation, valuation, market data, historical sync schedules and recovery, and history component management.
---

1. Verify the requested command with `strathive … --help`. Use the installed CLI's options and default JSON envelope; report a version mismatch if a required command is absent.
2. Select the workflow reference:
   - Accounts, strategy definitions, run versions, instructions, executed trades, supervision, reconciliation and reviews: [ledger](references/ledger.md). Read [structured inputs](references/inputs.md) for holdings, strategy definitions, instruction terms, activity settings, pending fills or broker snapshots.
   - Quotes, historical OHLCV, adjustment, aggregation, exports, manual sync, scheduling or backfill recovery: [market data](references/market.md).
   - Installing, repairing, inspecting or removing the optional history component: [components](references/components.md).
3. Pass a user-selected ledger through the global `--db PATH` option. Market-data and component commands can run without a ledger. Resolve requested identities and scope before mutations; pass input as data rather than shell syntax.
4. Report the CLI's actual outcome, including missing prices, incomplete coverage and degraded quotes. The history component is optional; installing it does not start a market-wide collection or a timer, and uninstalling it retains historical data and the ledger.
