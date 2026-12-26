"""Immutable, separately versioned close files. The mutable head only selects a batch."""
from sqlalchemy import Column, ForeignKey, Index, Integer, JSON, String, UniqueConstraint


def register(table, key, value):
    table("close_generation", key("id", "account.id", primary_key=True),
          value("generation", Integer), Column("failure", String), Column("checked_at", String),
          Column("sessions", JSON), Column("first_scheduled", String))
    batches = table("close_batch", key("id", primary_key=True), key("account_id", "account.id"),
                    value("date"), value("cutoff"), Column("previous_date", String),
                    value("revision", Integer), Column("previous_id", ForeignKey("close_batch.id")),
                    value("known_at"), value("created_at"), value("actor"), value("reason"),
                    value("ledger_revision", Integer), value("origin"), value("signature"),
                    value("account", JSON), value("prices", JSON), value("strategy_rows", JSON),
                    UniqueConstraint("account_id", "date", "revision"))
    Index("close_account_dates", batches.c.account_id, batches.c.date)
    rows = table("strategy_close", key("id", primary_key=True), key("strategy_id", "strategy.id"),
                 value("date"), value("revision", Integer), value("known_at"), value("origin"),
                 value("signature"), value("record", JSON), value("lineage", JSON),
                 UniqueConstraint("strategy_id", "date", "revision"))
    Index("close_strategy_dates", rows.c.strategy_id, rows.c.date)
    heads = table("close_head", key("id", primary_key=True), key("account_id", "account.id"),
                  value("date"), value("cutoff"), Column("previous_date", String), key("batch_id", "close_batch.id"),
                  value("dirty", Integer), value("missing", Integer), value("attempt", Integer),
                  UniqueConstraint("account_id", "date"))
    Index("close_affected", heads.c.account_id, heads.c.cutoff)
