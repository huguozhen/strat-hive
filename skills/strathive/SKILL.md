---
name: strathive
description: Work with a StratHive business MCP server as the user's steward or as a strategy agent — strategies and versions, trade instructions, their pushed notices and event feed, fills, supervision and reviews, broker reconciliation, valuation, intraday order books and minute bars, watch lists and historical market data. Use when StratHive MCP tools are connected.
---

1. Use only the StratHive MCP tools listed for your token. A missing tool means the token is not granted that action: tell the user to ask the operator for the grant. There is no business CLI to fall back on.
2. Read [roles](references/roles.md) first: the tools listed tell whether you are the steward (records the person's replies and fills) or a strategy agent (develops and runs one strategy, submits instructions). Then select the workflow reference:
   - Sessions, market data quality, watch lists, write safety and the intraday playbook: [MCP usage](references/mcp.md).
   - A strategy script or program that watches the market, submits instructions or follows the event feed over plain HTTP: [scripts](references/scripts.md).
   - Accounts, strategy definitions, versions, instructions, executed trades, supervision, reconciliation and reviews: [ledger](references/ledger.md). Read [structured arguments](references/inputs.md) for holdings, strategy definitions, instruction terms, monitoring policies, pending fills, broker snapshots and corrections.
3. Use one strategy ID throughout. Stewards file names and descriptions only, leave the method to the strategy agent and allocate actual cash only at start or handoff. Method changes take effect immediately. Confirm irreversible liquidation explicitly. It permits reductions only until the steward closes the empty strategy.
4. Resolve securities, strategies and accounts before writes and confirm critical writes with the user. Give every write a fresh `request_id` and keep it; retry a timed-out write with the same `request_id` and identical arguments.
5. Report the actual outcome, including missing prices, incomplete coverage, stale or unavailable order books and degraded quotes. Service, token, schedule and data-source problems belong to the operator: report the error code to the user rather than working around it.
