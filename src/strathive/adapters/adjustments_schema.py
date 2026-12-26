"""Additional evidence for the existing ledger. None of these tables carries a second balance."""
from sqlalchemy import Column, ForeignKey, Integer, JSON, String, UniqueConstraint


def register(table, key, value):
    table("exit_cutoff", key("id", "strategy_state_event.id", primary_key=True),
          value("event_id", Integer))
    table("trade_fact_link", key("id", primary_key=True), key("account_id", "account.id", index=True),
          key("fact_id", "trade_fact.id"), Column("trade_id", Integer), value("recorded_at"))
    table("adjustment_void", key("id", primary_key=True), key("account_id", "account.id", index=True),
          key("strategy_id", "strategy.id"), value("event_id", Integer, unique=True),
          value("previous", JSON), value("actor"), value("reason"), value("recorded_at"))
    table("ledger_issue", key("id", primary_key=True), key("account_id", "account.id", index=True),
          Column("strategy_id", ForeignKey("strategy.id"), index=True), value("kind"),
          value("source"), value("reference"), value("actor"), value("occurred_at"), value("recorded_at"),
          Column("symbol", String), value("reason"), value("evidence"), value("is_lead", Integer),
          Column("supersedes_id", ForeignKey("ledger_issue.id")),
          UniqueConstraint("account_id", "actor", "source", "reference"))
    table("ledger_issue_resolution", key("id", primary_key=True),
          key("account_id", "account.id", index=True), key("issue_id", "ledger_issue.id", unique=True),
          value("actor"), value("recorded_at"), value("outcome"), value("evidence"))
