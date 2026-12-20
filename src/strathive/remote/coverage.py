"""Where every v0.2 CLI command went: business commands were retired to MCP tools (v0.3);
administration stays on the service machine's CLI and is never exposed over MCP.

RETIRED feeds the release notes' old-command table; tests keep both in step with the CLI.
"""

RETIRED = {
    "reconcile": "reconciliation_compare",
    "strategy create": "strategy_create",
    "strategy list": "strategy_query",
    "strategy show": "strategy_query",
    "strategy edit": "strategy_update",
    "strategy version enable": "strategy_update",
    "strategy version create": "strategy_update",
    "strategy version list": "strategy_query",
    "strategy version show": "strategy_query",
    "account open": "account_open",
    "account list": "account_query",
    "account show": "account_query",
    "account edit": "account_update",
    "account deposit": "account_cash_flow",
    "account withdraw": "account_cash_flow",
    "run create": "strategy_create",
    "run start": "strategy_start",
    "run close": "strategy_close",
    "run list": "strategy_query",
    "run show": "strategy_query",
    "run status": "strategy_set_state",
    "run pause": "strategy_set_state",
    "run resume": "strategy_set_state",
    "run performance": "strategy_performance",  # --save maps to review_save(kind="performance")
    "run version apply": "strategy_update",
    "run version list": "strategy_query",
    "run activity add": "strategy_activity_add",
    "run activity list": "strategy_query",
    "run monitoring configure": "strategy_monitoring_configure",
    "run monitoring status": "strategy_query",
    "run review create": "review_save",
    "run review show": "review_query",
    "run review list": "review_query",
    "trade add": "trade_record",
    "trade show": "trade_query",
    "trade list": "trade_query",
    "trade edit": "trade_correct",
    "trade delete": "trade_void",
    "trade void": "trade_void",
    "trade audit": "trade_query",
    "trade fact receive": "pending_fill_receive",
    "trade fact list": "pending_fill_query",
    "trade fact resolve": "pending_fill_resolve",
    "valuation account": "valuation_query",
    "valuation run": "valuation_query",
    "valuation complete": "valuation_complete",
    "instruction submit": "instruction_submit",
    "instruction accept": "instruction_transition",
    "instruction reject": "instruction_transition",
    "instruction cancel": "instruction_transition",
    "instruction complete": "instruction_transition",
    "instruction reconfirm": "instruction_transition",
    "instruction note": "instruction_note",
    "instruction revise": "instruction_revise",
    "instruction show": "instruction_query",
    "instruction list": "instruction_query",
    "reconciliation record": "reconciliation_record",
    "reconciliation show": "reconciliation_query",
    "reconciliation list": "reconciliation_query",
    "report daily": "daily_report",
}

# Read-only diagnostics kept for operators; the same data is also offered to agents as MCP tools.
DIAGNOSTICS = {"security lookup": "security_lookup", "data bars": "history_bars", "data quote": "reference_quote"}

MANAGEMENT = frozenset({
    "setup", "db inspect", "db convert-strategies", "db resolve-delivery", "db init", "db backup", "db restore", *DIAGNOSTICS,
    "security import", "security sync", "security sync-status",
    "data configure", "data status", "data doctor", "data sync",
    "data history run", "data history backfill", "data history retry-cell", "data history fill-cell",
    "data history configure", "data history clear-minute-list", "data history schedule",
    "data history install", "data history uninstall", "data history init", "data history status",
    "data history inspect", "data history doctor", "data history report", "data history gaps",
    "data history maintain", "data history clean-staging",
    "data history repair-preview", "data history repair-apply", "data history index-sample",
    "data history extend-preview", "data history routes", "data history route",
    # Added by F003; server-side only.
    "remote serve", "remote status", "remote agent grant", "remote agent list", "remote agent revoke",
    "remote agent grants", "remote agent migration-plan", "remote notify add", "remote notify list", "remote notify remove", "remote notify test",
    "remote service register", "remote service enable", "remote service disable",
    "remote service status",
    "schedule register", "schedule enable", "schedule disable", "schedule status",
})


def retired_table():
    """Markdown table for the release notes, in CLI group order."""
    rows = "\n".join(f"| `strathive {command}` | `{tool}` |" for command, tool in RETIRED.items())
    return "| 已移除的命令 | MCP 工具 |\n| --- | --- |\n" + rows + "\n"
