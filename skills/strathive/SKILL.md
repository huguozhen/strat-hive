---
name: strathive
description: Use StratHive — through its business MCP server when connected, otherwise the local CLI — for strategy runs and versions, trade instructions and fills, supervision and reviews, broker reconciliation, valuation, intraday order books and minute bars, historical market data, sync schedules and history component management.
---

1. If StratHive MCP tools are available, use them for business work and follow [remote MCP usage](references/remote.md); only the tools listed for your token are yours to use. Otherwise verify the requested command with `strathive … --help` and use the installed CLI's options and default JSON envelope; report a version mismatch if a required command is absent.
2. Select the workflow reference:
   - Accounts, strategy definitions, run versions, instructions, executed trades, supervision, reconciliation and reviews: [ledger](references/ledger.md). Read [structured inputs](references/inputs.md) for holdings, strategy definitions, instruction terms, activity settings, pending fills or broker snapshots; MCP tools take the same content as structured arguments.
   - Quotes, historical OHLCV, adjustment, aggregation, exports, manual sync, scheduling or backfill recovery: [market data](references/market.md). Intraday books, minute bars and watch lists are MCP-only: [remote MCP usage](references/remote.md).
   - Installing, repairing, inspecting or removing the optional history component: [components](references/components.md).
3. With the CLI, pass a user-selected ledger through the global `--db PATH` option. Market-data and component commands can run without a ledger. Resolve requested identities and scope before mutations; pass input as data rather than shell syntax. Service, token and timer management (`strathive remote …`, `strathive schedule …`) stays on the service machine's CLI.
4. Report the actual outcome, including missing prices, incomplete coverage, stale or unavailable order books and degraded quotes. The history component is optional; installing it does not start a market-wide collection or a timer, and uninstalling it retains historical data and the ledger.
