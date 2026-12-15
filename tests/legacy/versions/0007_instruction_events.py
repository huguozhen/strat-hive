"""Instructions take effect on submission; ordered events and their delivery to the steward."""
from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"


def upgrade():
    with op.batch_alter_table("instruction_event", recreate="always") as batch:
        batch.drop_column("run_state_event_id")
    # Approval is gone: an accepted instruction is open, executing once it has a fill.
    op.execute("""
        UPDATE instruction SET status = CASE WHEN EXISTS (
            SELECT 1 FROM trade JOIN instruction_revision r ON r.id = trade.instruction_revision_id
            WHERE r.instruction_id = instruction.id) THEN 'executing' ELSE 'pending' END
        WHERE status = 'accepted'
    """)
    op.create_table(
        "event_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("run.id"), nullable=False),
        sa.Column("instruction_id", sa.Integer(), sa.ForeignKey("instruction.id")),
        sa.Column("occurred_at", sa.String(), nullable=False),
        sa.Column("recorded_at", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_event_log_run_id", "event_log", ["run_id"])
    op.create_index("ix_event_log_instruction_id", "event_log", ["instruction_id"])
    op.create_table(
        "notification_cursor",
        sa.Column("subscriber", sa.String(), primary_key=True),
        sa.Column("last_event_id", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
    )
    op.create_table(
        "notification_delivery",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("subscriber", sa.String(), nullable=False),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("event_log.id"), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_status", sa.Integer()),
        sa.Column("last_error", sa.String()),
        sa.Column("first_attempt_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.Column("delivered_at", sa.String()),
        sa.UniqueConstraint("subscriber", "event_id"),
    )
    op.create_index("ix_notification_delivery_event_id", "notification_delivery", ["event_id"])


def downgrade():
    raise RuntimeError("Restore the pre-upgrade backup to return to revision 0006.")
