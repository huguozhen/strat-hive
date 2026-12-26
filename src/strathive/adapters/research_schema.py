"""Append-only research. Historical trade identifiers survive corrections and voids."""
from sqlalchemy import Column, ForeignKey, Index, Integer, JSON, String, UniqueConstraint


def register(table, key, value):
    table("research_subject", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
          value("kind"), Column("intent_id", Integer), UniqueConstraint("strategy_id", "kind", "intent_id"))
    decisions = table("decision_revision", key("id", primary_key=True), key("strategy_id", "strategy.id"),
                      key("decision_id", "research_subject.id"), value("revision", Integer),
                      value("occurred_at"), value("received_at"), value("source"), value("action"), value("symbol"),
                      Column("activity_id", ForeignKey("strategy_activity.id")), Column("item", Integer),
                      value("payload", JSON), UniqueConstraint("decision_id", "revision"),
                      UniqueConstraint("activity_id", "item"))
    Index("decision_window", decisions.c.strategy_id, decisions.c.occurred_at, decisions.c.id)
    Index("decision_security", decisions.c.strategy_id, decisions.c.symbol, decisions.c.occurred_at)
    table("decision_order", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
          key("decision_revision_id", "decision_revision.id", index=True),
          key("instruction_revision_id", "instruction_revision.id", unique=True))
    table("decision_fill", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
          Column("decision_revision_id", ForeignKey("decision_revision.id")), value("trade_id", Integer, index=True),
          value("source"), value("reason"), value("recorded_at"))
    hypotheses = table("hypothesis_revision", key("id", primary_key=True), key("strategy_id", "strategy.id"),
                       key("hypothesis_id", "research_subject.id"), value("revision", Integer),
                       value("recorded_at"), value("operation"), value("source"), value("tracking"), value("result"),
                       Column("due_at", String), value("payload", JSON), UniqueConstraint("hypothesis_id", "revision"))
    Index("hypothesis_window", hypotheses.c.strategy_id, hypotheses.c.recorded_at)
    Index("hypothesis_due", hypotheses.c.strategy_id, hypotheses.c.tracking, hypotheses.c.due_at)
