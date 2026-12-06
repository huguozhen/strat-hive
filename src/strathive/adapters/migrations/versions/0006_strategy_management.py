"""Add strategy revisions, run timelines and management records."""
from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"


def upgrade():
    op.add_column("strategy", sa.Column("definition", sa.JSON(), nullable=False, server_default="{}"))
    op.add_column("strategy", sa.Column("revision", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("strategy", sa.Column("created_at", sa.String()))
    op.add_column("strategy", sa.Column("updated_at", sa.String()))
    op.add_column("strategy", sa.Column("system_key", sa.String()))
    op.create_index("uq_strategy_system_key", "strategy", ["system_key"], unique=True)
    op.add_column("strategy_version", sa.Column("definition", sa.JSON(), nullable=False, server_default="{}"))
    op.add_column("strategy_version", sa.Column("reason", sa.String(), nullable=False, server_default=""))
    op.create_index("uq_version_id_strategy", "strategy_version", ["id", "strategy_id"], unique=True)
    op.add_column("account", sa.Column("ledger_revision", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("run", sa.Column("strategy_id", sa.Integer()))
    op.execute("UPDATE run SET strategy_id = (SELECT strategy_id FROM strategy_version WHERE id = run.strategy_version_id)")
    with op.batch_alter_table("run", recreate="always") as batch:
        batch.alter_column("strategy_version_id", existing_type=sa.Integer(), nullable=True)
        batch.alter_column("strategy_id", existing_type=sa.Integer(), nullable=False)
        batch.create_foreign_key("fk_run_strategy", "strategy", ["strategy_id"], ["id"])
        batch.create_foreign_key("fk_run_start_version", "strategy_version",
                                 ["strategy_version_id", "strategy_id"], ["id", "strategy_id"])
        batch.add_column(sa.Column("revision", sa.Integer(), nullable=False, server_default="1"))
        batch.add_column(sa.Column("purpose", sa.String()))
    with op.batch_alter_table("opening_position") as batch:
        batch.alter_column("position_date", existing_type=sa.String(), nullable=True)
    op.execute("UPDATE run SET status = 'closed' WHERE status = 'ended'")
    for statement in NEW_TABLES:
        op.execute(statement)
    op.execute("ALTER TABLE strategy_version ADD COLUMN review_id INTEGER REFERENCES run_review(id)")
    op.execute("ALTER TABLE trade ADD COLUMN instruction_revision_id INTEGER REFERENCES instruction_revision(id)")
    op.add_column("trade", sa.Column("external_source", sa.String()))
    op.add_column("trade", sa.Column("external_trade_id", sa.String()))
    op.create_index("ix_trade_source_id", "trade", ["external_source", "external_trade_id"])
    op.execute("""
        CREATE TRIGGER run_version_same_strategy BEFORE INSERT ON run_version_event
        WHEN (SELECT strategy_id FROM run WHERE id=NEW.run_id) !=
             (SELECT strategy_id FROM strategy_version WHERE id=NEW.version_id)
        BEGIN SELECT RAISE(ABORT, 'run and version must have the same strategy'); END
    """)
    op.execute("""
        INSERT INTO run_version_event (run_id, version_id, effective_at, recorded_at, source, reason)
        SELECT id, strategy_version_id, started_at, strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now'),
               'migration', 'Existing version binding'
        FROM run WHERE started_at IS NOT NULL
    """)
    op.execute("""
        INSERT INTO run_state_event (run_id, status, effective_at, recorded_at, reason, source)
        SELECT id, status,
               CASE WHEN status = 'closed' THEN closed_at WHEN status = 'active' THEN started_at
                    ELSE NULL END,
               strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now'), 'Existing run state', 'migration'
        FROM run WHERE (status = 'active' AND started_at IS NOT NULL)
                    OR (status = 'closed' AND closed_at IS NOT NULL)
    """)


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup to return to revision 0005.")


NEW_TABLES = (
    """CREATE TABLE run_review (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	created_at VARCHAR NOT NULL,
	kind VARCHAR NOT NULL,
	as_of VARCHAR NOT NULL,
	signature VARCHAR NOT NULL,
	content JSON NOT NULL,
	snapshot JSON NOT NULL,
	previous_id INTEGER,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES run (id),
	FOREIGN KEY(previous_id) REFERENCES run_review (id)
)""",
    "CREATE INDEX ix_run_review_run_id ON run_review (run_id)",
    """CREATE TABLE run_version_event (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	version_id INTEGER NOT NULL,
	effective_at VARCHAR NOT NULL,
	recorded_at VARCHAR NOT NULL,
	source VARCHAR NOT NULL,
	reason VARCHAR NOT NULL,
	review_id INTEGER,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES run (id),
	FOREIGN KEY(version_id) REFERENCES strategy_version (id),
	FOREIGN KEY(review_id) REFERENCES run_review (id)
)""",
    "CREATE INDEX ix_run_version_event_run_id ON run_version_event (run_id)",
    """CREATE TABLE run_state_event (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	status VARCHAR NOT NULL,
	effective_at VARCHAR NOT NULL,
	recorded_at VARCHAR NOT NULL,
	reason VARCHAR NOT NULL,
	source VARCHAR NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES run (id)
)""",
    "CREATE INDEX ix_run_state_event_run_id ON run_state_event (run_id)",
    """CREATE TABLE instruction (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	symbol VARCHAR NOT NULL,
	side VARCHAR NOT NULL,
	status VARCHAR NOT NULL,
	revision INTEGER NOT NULL,
	created_at VARCHAR NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES run (id),
	FOREIGN KEY(symbol) REFERENCES instrument (symbol)
)""",
    "CREATE INDEX ix_instruction_run_id ON instruction (run_id)",
    """CREATE TABLE instruction_revision (
	id INTEGER NOT NULL,
	instruction_id INTEGER NOT NULL,
	number INTEGER NOT NULL,
	decision_version_id INTEGER,
	terms JSON NOT NULL,
	created_at VARCHAR NOT NULL,
	reason VARCHAR NOT NULL,
	source VARCHAR NOT NULL,
	evidence JSON NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (instruction_id, number),
	FOREIGN KEY(instruction_id) REFERENCES instruction (id),
	FOREIGN KEY(decision_version_id) REFERENCES strategy_version (id)
)""",
    "CREATE INDEX ix_instruction_revision_instruction_id ON instruction_revision (instruction_id)",
    """CREATE TABLE instruction_event (
	id INTEGER NOT NULL,
	instruction_id INTEGER NOT NULL,
	instruction_revision_id INTEGER NOT NULL,
	action VARCHAR NOT NULL,
	recorded_at VARCHAR NOT NULL,
	reason VARCHAR NOT NULL,
	run_state_event_id INTEGER,
	PRIMARY KEY (id),
	FOREIGN KEY(instruction_id) REFERENCES instruction (id),
	FOREIGN KEY(instruction_revision_id) REFERENCES instruction_revision (id),
	FOREIGN KEY(run_state_event_id) REFERENCES run_state_event (id)
)""",
    "CREATE INDEX ix_instruction_event_instruction_id ON instruction_event (instruction_id)",
    """CREATE TABLE trade_audit (
	id INTEGER NOT NULL,
	account_id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	trade_id INTEGER NOT NULL,
	action VARCHAR NOT NULL,
	reason VARCHAR NOT NULL,
	recorded_at VARCHAR NOT NULL,
	previous JSON NOT NULL,
	result JSON,
	PRIMARY KEY (id),
	FOREIGN KEY(account_id) REFERENCES account (id),
	FOREIGN KEY(run_id) REFERENCES run (id)
)""",
    "CREATE INDEX ix_trade_audit_account_id ON trade_audit (account_id)",
    """CREATE TABLE trade_fact (
	id INTEGER NOT NULL,
	account_id INTEGER NOT NULL,
	candidate_run_id INTEGER,
	occurred_at VARCHAR NOT NULL,
	received_at VARCHAR NOT NULL,
	source VARCHAR NOT NULL,
	external_trade_id VARCHAR,
	payload JSON NOT NULL,
	reason VARCHAR NOT NULL,
	resolved_trade_id INTEGER,
	PRIMARY KEY (id),
	UNIQUE (account_id, source, external_trade_id),
	FOREIGN KEY(account_id) REFERENCES account (id),
	FOREIGN KEY(candidate_run_id) REFERENCES run (id),
	FOREIGN KEY(resolved_trade_id) REFERENCES trade (id)
)""",
    "CREATE INDEX ix_trade_fact_account_id ON trade_fact (account_id)",
    """CREATE TABLE run_activity (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	kind VARCHAR NOT NULL,
	source VARCHAR NOT NULL,
	external_event_id VARCHAR,
	execution_id VARCHAR,
	occurred_at VARCHAR NOT NULL,
	received_at VARCHAR NOT NULL,
	summary VARCHAR NOT NULL,
	evidence JSON NOT NULL,
	version_id INTEGER,
	PRIMARY KEY (id),
	UNIQUE (run_id, source, external_event_id),
	FOREIGN KEY(run_id) REFERENCES run (id),
	FOREIGN KEY(version_id) REFERENCES strategy_version (id)
)""",
    "CREATE INDEX ix_run_activity_run_id ON run_activity (run_id)",
    """CREATE TABLE run_monitoring_policy (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	revision INTEGER NOT NULL,
	configured_at VARCHAR NOT NULL,
	configuration JSON NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (run_id, revision),
	FOREIGN KEY(run_id) REFERENCES run (id)
)""",
    "CREATE INDEX ix_run_monitoring_policy_run_id ON run_monitoring_policy (run_id)",
    """CREATE TABLE reconciliation (
	id INTEGER NOT NULL,
	account_id INTEGER NOT NULL,
	snapshot_at VARCHAR NOT NULL,
	recorded_at VARCHAR NOT NULL,
	source VARCHAR NOT NULL,
	ledger_revision INTEGER NOT NULL,
	snapshot JSON NOT NULL,
	result JSON NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(account_id) REFERENCES account (id)
)""",
    "CREATE INDEX ix_reconciliation_account_id ON reconciliation (account_id)",
)
