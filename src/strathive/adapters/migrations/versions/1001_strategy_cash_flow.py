"""Guard the new ledger event vocabulary against readers that ignore unknown events."""

revision = "1001"
down_revision = "1000"


def upgrade():
    # No DDL changes. Pre-1001 readers must refuse to replay allocate/release events.
    pass
