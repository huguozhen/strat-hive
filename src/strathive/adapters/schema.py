from sqlalchemy import CheckConstraint, Index, text, JSON, Column, ForeignKey, ForeignKeyConstraint, Integer, MetaData, String, Table, UniqueConstraint

metadata = MetaData()

def table(name, *columns, **kwargs):
    return Table(name, metadata, *columns, **kwargs)

def key(name, target=None, **kwargs):
    args = [ForeignKey(target)] if target else []
    return Column(name, Integer, *args, nullable=False, **kwargs)

def value(name, kind=String, **kwargs):
    return Column(name, kind, nullable=False, **kwargs)

instruments = table("instrument", Column("symbol", String, primary_key=True),
                    value("code"), value("market"), value("kind"), value("name"), value("full_name"))

strategies = table("strategy", key("id", primary_key=True), value("name"), value("description"),
                   value("definition", JSON), value("revision", Integer),
                   Column("created_at", String), Column("updated_at", String),
                   value("status"), value("purpose"), Column("account_id", ForeignKey("account.id"), index=True),
                   Column("started_at", String), Column("closed_at", String),
                   UniqueConstraint("account_id", "id"),
                   CheckConstraint("status IN ('draft','active','paused','liquidating','closed')"),
                   CheckConstraint("(status = 'draft') = (account_id IS NULL) AND (status = 'draft') = (started_at IS NULL)"),
                   CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)"))
Index("one_carryover", strategies.c.account_id, unique=True, sqlite_where=text("purpose='carryover'"))

accounts = table("account", key("id", primary_key=True), value("name"), value("commission_rate"),
                 value("etf_commission_rate"), value("opened_at"), value("initial_cash", Integer),
                 value("current", JSON), value("ledger_revision", Integer))

versions = table("strategy_version", key("id", primary_key=True), key("strategy_id", "strategy.id"),
                 value("number", Integer), value("created_at"), value("name"), value("description"),
                 value("source"), value("created_by"), Column("restored_from_version_id", ForeignKey("strategy_version.id")),
                 value("definition", JSON), value("reason"), Column("review_id", ForeignKey("strategy_review.id")),
                 UniqueConstraint("strategy_id", "number"), UniqueConstraint("id", "strategy_id"))

origins = table("strategy_origin", key("strategy_id", "strategy.id", primary_key=True),
                key("source_strategy_id", "strategy.id"), Column("source_version_id", Integer),
                Column("source_revision", Integer), value("snapshot_digest"), value("created_by"), value("created_at"),
                CheckConstraint("strategy_id != source_strategy_id AND (source_version_id IS NULL) != (source_revision IS NULL)"),
                ForeignKeyConstraint(["source_version_id", "source_strategy_id"],
                                     ["strategy_version.id", "strategy_version.strategy_id"]))

opening = table("opening_position", key("id", primary_key=True), key("strategy_id", "strategy.id"),
                value("symbol", ForeignKey("instrument.symbol")), value("quantity", Integer),
                value("unit_cost"), Column("position_date", String), Column("valuation_price", String), Column("valuation_meta", JSON),
                UniqueConstraint("strategy_id", "symbol"))

events = table("ledger_event", key("id", primary_key=True), key("account_id", "account.id", index=True),
               Column("strategy_id", ForeignKey("strategy.id")), value("effective_at"), value("kind"),
               value("amount", Integer), value("details", JSON), Column("successor_strategy_id", Integer),
               ForeignKeyConstraint(["account_id", "strategy_id"], ["strategy.account_id", "strategy.id"]),
               ForeignKeyConstraint(["account_id", "successor_strategy_id"], ["strategy.account_id", "strategy.id"]),
               CheckConstraint("successor_strategy_id IS NULL OR (kind='close' AND strategy_id != successor_strategy_id)"),
               sqlite_autoincrement=True)
for kind in ("start", "close"):
    Index("one_" + kind, events.c.strategy_id, unique=True, sqlite_where=events.c.kind == kind)
Index("one_handoff", events.c.successor_strategy_id, unique=True)


requests = table("write_request", Column("id", String, primary_key=True), value("fingerprint"),
                 value("result", JSON))

trades = table("trade", key("id", "ledger_event.id", primary_key=True), key("strategy_id", "strategy.id"),
               value("symbol", ForeignKey("instrument.symbol")), value("side"),
               value("quantity", Integer), value("price"), value("commission_rate"),
               value("calculated", JSON), value("fees", JSON), value("overrides", JSON),
               value("reason"), value("note"), Column("instruction_revision_id", ForeignKey("instruction_revision.id")),
               Column("external_source", String), Column("external_trade_id", String))


strategy_versions = table("strategy_version_event", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                     key("version_id", "strategy_version.id"),
                     ForeignKeyConstraint(["version_id","strategy_id"], ["strategy_version.id","strategy_version.strategy_id"]),
                     value("effective_at"), value("recorded_at"),
                     value("source"), value("reason"), Column("review_id", ForeignKey("strategy_review.id")))

strategy_states = table("strategy_state_event", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                   value("status"), value("effective_at"), value("recorded_at"), value("reason"), value("source"))

Index("one_exit", strategy_states.c.strategy_id, unique=True, sqlite_where=text("status='liquidating'"))
exits = table("strategy_exit_snapshot", key("id", primary_key=True), key("state_event_id", "strategy_state_event.id"),
              value("revision", Integer), value("actor"), value("cash"), value("positions", JSON),
              value("prices", JSON), value("missing", JSON), value("ledger_revision", Integer), value("recorded_at"),
              UniqueConstraint("state_event_id", "revision"))

instructions = table("instruction", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                     value("symbol", ForeignKey("instrument.symbol")), value("side"), value("status"),
                     value("revision", Integer), value("created_at"))

instruction_revisions = table("instruction_revision", key("id", primary_key=True),
                              key("instruction_id", "instruction.id", index=True), value("number", Integer),
                              Column("decision_version_id", ForeignKey("strategy_version.id")),
                              value("terms", JSON), value("created_at"), value("reason"), value("source"),
                              value("evidence", JSON), UniqueConstraint("instruction_id", "number"))

instruction_events = table("instruction_event", key("id", primary_key=True),
                           key("instruction_id", "instruction.id", index=True),
                           key("instruction_revision_id", "instruction_revision.id"),
                           value("action"), value("recorded_at"), value("reason"))

trade_audit = table("trade_audit", key("id", primary_key=True), key("account_id", "account.id", index=True),
                    key("strategy_id", "strategy.id"), value("trade_id", Integer), value("action"), value("reason"),
                    value("recorded_at"), value("previous", JSON), Column("result", JSON))

trade_facts = table("trade_fact", key("id", primary_key=True), key("account_id", "account.id", index=True),
                    Column("candidate_strategy_id", ForeignKey("strategy.id")), value("occurred_at"),
                    value("received_at"), value("source"), Column("external_trade_id", String),
                    value("payload", JSON), value("reason"), Column("resolved_trade_id", ForeignKey("trade.id")),
                    UniqueConstraint("account_id", "source", "external_trade_id"))

activities = table("strategy_activity", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                   value("kind"), value("source"), Column("external_event_id", String), Column("execution_id", String),
                   value("occurred_at"), value("received_at"), value("summary"), value("evidence", JSON),
                   Column("version_id", ForeignKey("strategy_version.id")),
                   UniqueConstraint("strategy_id", "source", "external_event_id"))

policies = table("strategy_monitoring_policy", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                 value("revision", Integer), value("configured_at"), value("configuration", JSON),
                 UniqueConstraint("strategy_id", "revision"))

reconciliations = table("reconciliation", key("id", primary_key=True), key("account_id", "account.id", index=True),
                        value("snapshot_at"), value("recorded_at"), value("source"),
                        value("ledger_revision", Integer), value("snapshot", JSON), value("result", JSON))

reviews = table("strategy_review", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                value("created_at"), value("kind"), value("as_of"), value("signature"),
                value("content", JSON), value("snapshot", JSON), Column("previous_id", ForeignKey("strategy_review.id")))

event_log = table("event_log", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                  Column("instruction_id", ForeignKey("instruction.id"), index=True), value("name"),
                  value("occurred_at"), value("recorded_at"), value("source"), value("data", JSON),
                  sqlite_autoincrement=True)

notification_cursors = table("notification_cursor", Column("subscriber", String, primary_key=True),
                             value("last_event_id", Integer), value("updated_at"))

notification_deliveries = table("notification_delivery", key("id", primary_key=True), value("subscriber"),
                                key("event_id", "event_log.id", index=True), value("status"),
                                value("attempts", Integer), Column("last_status", Integer),
                                Column("last_error", String), value("first_attempt_at"), value("updated_at"),
                                Column("delivered_at", String), UniqueConstraint("subscriber", "event_id"))

# Revision 1000/1001 share one schema. Later tables are added atomically by 1002.
BASE_TABLES = frozenset(metadata.tables)
from . import adjustments_schema, archive_schema, research_schema

for module in (adjustments_schema, archive_schema, research_schema):
    module.register(table, key, value)

assessments = table("assessment", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                    value("revision", Integer), value("effective_at"), value("actor"), value("confirmation"),
                    value("terms", JSON), UniqueConstraint("strategy_id", "revision"))

points = table("benchmark_point", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
               value("benchmark"), value("session"), value("revision", Integer), value("point"), value("source"),
               value("recorded_at"), value("actor"), value("reason"),
               UniqueConstraint("strategy_id", "benchmark", "session", "revision"))

observations = table("service_observation", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                     value("task"), value("due_at"), value("recorded_at"), value("actor"), value("state"),
                     value("evidence"), value("subject"), value("revision", Integer),
                     UniqueConstraint("strategy_id", "task", "due_at", "revision"))

mandates = table("mandate", key("id", primary_key=True), key("strategy_id", "strategy.id", index=True),
                 value("role"), value("subject"), value("scope"), value("effective_at"), value("actor"),
                 value("confirmation"), value("revision", Integer), UniqueConstraint("strategy_id", "role", "revision"))
