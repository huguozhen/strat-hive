from sqlalchemy import JSON, Column, ForeignKey, ForeignKeyConstraint, Integer, MetaData, String, Table, UniqueConstraint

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
                   Column("system_key", String, unique=True))

accounts = table("account", key("id", primary_key=True), value("name"), value("commission_rate"),
                 value("etf_commission_rate"), value("opened_at"), value("initial_cash", Integer),
                 value("current", JSON), value("ledger_revision", Integer))

versions = table("strategy_version", key("id", primary_key=True), key("strategy_id", "strategy.id"),
                 value("number", Integer), value("created_at"), value("name"), value("description"),
                 value("source"), value("definition", JSON), value("reason"), Column("review_id", ForeignKey("run_review.id")),
                 UniqueConstraint("strategy_id", "number"), UniqueConstraint("id", "strategy_id"))

runs = table("run", key("id", primary_key=True), Column("strategy_version_id", ForeignKey("strategy_version.id")),
             key("strategy_id", "strategy.id"),
             key("account_id", "account.id", index=True), value("name"), value("status"),
             Column("started_at", String), Column("closed_at", String), Column("legacy_status", String),
             value("opening_cash", Integer), value("revision", Integer), Column("purpose", String),
             ForeignKeyConstraint(["strategy_version_id", "strategy_id"],
                                  ["strategy_version.id", "strategy_version.strategy_id"]))

opening = table("opening_position", key("id", primary_key=True), key("run_id", "run.id"),
                value("symbol", ForeignKey("instrument.symbol")), value("quantity", Integer),
                value("unit_cost"), Column("position_date", String), Column("valuation_price", String), Column("valuation_meta", JSON),
                UniqueConstraint("run_id", "symbol"))

events = table("ledger_event", key("id", primary_key=True), key("account_id", "account.id", index=True),
               Column("run_id", ForeignKey("run.id")), value("effective_at"), value("kind"),
               value("amount", Integer), value("details", JSON), sqlite_autoincrement=True)

requests = table("write_request", Column("id", String, primary_key=True), value("fingerprint"),
                 value("result", JSON))

trades = table("trade", key("id", "ledger_event.id", primary_key=True), key("run_id", "run.id"),
               value("symbol", ForeignKey("instrument.symbol")), value("side"),
               value("quantity", Integer), value("price"), value("commission_rate"),
               value("calculated", JSON), value("fees", JSON), value("overrides", JSON),
               value("reason"), value("note"), Column("instruction_revision_id", ForeignKey("instruction_revision.id")),
               Column("external_source", String), Column("external_trade_id", String))


run_versions = table("run_version_event", key("id", primary_key=True), key("run_id", "run.id", index=True),
                     key("version_id", "strategy_version.id"), value("effective_at"), value("recorded_at"),
                     value("source"), value("reason"), Column("review_id", ForeignKey("run_review.id")))

run_states = table("run_state_event", key("id", primary_key=True), key("run_id", "run.id", index=True),
                   value("status"), value("effective_at"), value("recorded_at"), value("reason"), value("source"))

instructions = table("instruction", key("id", primary_key=True), key("run_id", "run.id", index=True),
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
                    key("run_id", "run.id"), value("trade_id", Integer), value("action"), value("reason"),
                    value("recorded_at"), value("previous", JSON), Column("result", JSON))

trade_facts = table("trade_fact", key("id", primary_key=True), key("account_id", "account.id", index=True),
                    Column("candidate_run_id", ForeignKey("run.id")), value("occurred_at"),
                    value("received_at"), value("source"), Column("external_trade_id", String),
                    value("payload", JSON), value("reason"), Column("resolved_trade_id", ForeignKey("trade.id")),
                    UniqueConstraint("account_id", "source", "external_trade_id"))

activities = table("run_activity", key("id", primary_key=True), key("run_id", "run.id", index=True),
                   value("kind"), value("source"), Column("external_event_id", String), Column("execution_id", String),
                   value("occurred_at"), value("received_at"), value("summary"), value("evidence", JSON),
                   Column("version_id", ForeignKey("strategy_version.id")),
                   UniqueConstraint("run_id", "source", "external_event_id"))

policies = table("run_monitoring_policy", key("id", primary_key=True), key("run_id", "run.id", index=True),
                 value("revision", Integer), value("configured_at"), value("configuration", JSON),
                 UniqueConstraint("run_id", "revision"))

reconciliations = table("reconciliation", key("id", primary_key=True), key("account_id", "account.id", index=True),
                        value("snapshot_at"), value("recorded_at"), value("source"),
                        value("ledger_revision", Integer), value("snapshot", JSON), value("result", JSON))

reviews = table("run_review", key("id", primary_key=True), key("run_id", "run.id", index=True),
                value("created_at"), value("kind"), value("as_of"), value("signature"),
                value("content", JSON), value("snapshot", JSON), Column("previous_id", ForeignKey("run_review.id")))

event_log = table("event_log", key("id", primary_key=True), key("run_id", "run.id", index=True),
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
