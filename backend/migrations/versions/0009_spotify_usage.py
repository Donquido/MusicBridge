"""Preserve pre-metering estimates independently of future match edits."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "spotify_usage",
        sa.Column(
            "migration_id",
            sa.Integer,
            sa.ForeignKey("migrations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("pass_number", sa.Integer, primary_key=True),
        sa.Column("operation", sa.String, primary_key=True),
        sa.Column("track_key", sa.Integer, primary_key=True),
        *(
            sa.Column(name, sa.Integer, nullable=False, server_default="0")
            for name in (
                "attempts",
                "retries",
                "after_refresh",
                "rate_limited",
                "quota_exceeded",
                "cache_hits",
            )
        ),
    )
    op.execute("""
        INSERT INTO spotify_usage (migration_id, pass_number, operation, track_key, attempts)
        SELECT migration_id, 0, 'legacy', track_id, search_attempts FROM matches
    """)


def downgrade() -> None:
    op.drop_table("spotify_usage")
