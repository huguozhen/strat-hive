---
name: strathive-admin
description: Operate a StratHive service machine with its administration CLI — installation and setup, ledger initialization, backup and restore, the security catalog, data sources and diagnostics, the optional history component and its synchronization, systemd schedules, and the business MCP service with its agent tokens, roles and instruction push to the instruction desk. Not for business records, which agents handle over MCP.
---

1. Run on the service machine. Check each command with `strathive … --help`, rely on its JSON envelope and exit code, and report a version mismatch if a required command is absent. Business work (accounts, strategies, trades, reviews) is not available here; it goes through the StratHive MCP tools of the authorized business role.
2. Select the workflow reference:
   - The MCP service, agent tokens and grants, schedules, ledger backup and restore: [service operations](references/service.md).
   - Data sources, read-only market diagnostics, history sync, backfill, gaps and maintenance: [sync](references/sync.md).
   - Installing, repairing, inspecting or removing the optional history component: [components](references/components.md).
3. Pass a user-selected ledger through the global `--db PATH` option. Data, component and schedule commands need no ledger.
4. Before an irreversible or disruptive action — restoring a ledger, uninstalling a component, revoking or rotating a token, stopping the service, re-registering schedules — show the user its effect and get explicit confirmation. Never print tokens or source credentials into the conversation.
