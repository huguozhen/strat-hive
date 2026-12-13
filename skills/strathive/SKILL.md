---
name: strathive
description: Work with a StratHive business MCP server — strategy runs and versions, trade instructions and fills, supervision and reviews, broker reconciliation, valuation, intraday order books and minute bars, watch lists and historical market data. Use when StratHive MCP tools are connected.
---

1. Use only the StratHive MCP tools listed for your token. A missing tool means the token is not granted that action: tell the user to ask the operator for the grant. There is no business CLI to fall back on.
2. Select the workflow reference:
   - Sessions, market data quality, watch lists, write safety and the intraday playbook: [MCP usage](references/mcp.md).
   - A script or program that watches the market or reads the ledger over plain HTTP: [scripts](references/scripts.md).
   - Accounts, strategy definitions, run versions, instructions, executed trades, supervision, reconciliation and reviews: [ledger](references/ledger.md). Read [structured arguments](references/inputs.md) for holdings, strategy definitions, instruction terms, monitoring policies, pending fills, broker snapshots and corrections.
3. Resolve securities, runs and accounts before writes and confirm critical writes with the user. Give every write a fresh `request_id` and keep it; retry a timed-out write with the same `request_id` and identical arguments.
4. Report the actual outcome, including missing prices, incomplete coverage, stale or unavailable order books and degraded quotes. Service, token, schedule and data-source problems belong to the operator: report the error code to the user rather than working around it.
