"""Identify affected valuation cut-offs in the same transaction as a change in facts."""

WATCH = frozenset({"ledger_event", "trade", "opening_position", "strategy_exit_snapshot",
                   "strategy_state_event", "strategy_version_event", "reconciliation", "trade_fact",
                   "ledger_issue", "ledger_issue_resolution", "trade_fact_link"})


def invalidate(tx, entity, previous, result):
    if previous == result:
        return
    row = result or previous
    if entity == "strategy_version_event" and row.get("source") == "migration":
        # The 0007 importer creates method bindings before the strategy itself.
        return
    if entity == "trade":
        # The original event insert, retiming and void already cover the other cases.
        fields = ("symbol", "side", "quantity", "price", "fees", "overrides")
        if not previous or not result or all(previous[k] == result[k] for k in fields):
            return
        row = tx.get("ledger_event", row["id"])
    elif entity == "strategy_exit_snapshot":
        row = tx.get("strategy_state_event", row["state_event_id"])
    elif entity == "ledger_issue_resolution":
        row = tx.get("ledger_issue", row["issue_id"])
    elif entity == "trade_fact_link":
        row = tx.get("trade_fact", row["fact_id"])
    if row.get("is_lead"):
        return
    account_id = row.get("account_id")
    when = row.get("effective_at") or row.get("snapshot_at") or row.get("occurred_at")
    if account_id is None:
        strategy = tx.get("strategy", row["strategy_id"])
        account_id = strategy["account_id"]
        when = when or strategy["started_at"]
    if account_id is not None and when is not None:
        if entity == "ledger_event" and previous:
            when = min(when, previous["effective_at"])
        tx.invalidate_closes(account_id, when)
