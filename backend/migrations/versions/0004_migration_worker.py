"""Persist the worker phase, waits and source checkpoints.

Revision ID: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # All migrations created by earlier versions already have a source snapshot.
    op.add_column(
        "migrations",
        sa.Column("phase", sa.String(), server_default="MATCHING", nullable=False),
    )
    op.add_column("migrations", sa.Column("resume_at", sa.Float()))
    op.add_column(
        "migrations",
        sa.Column(
            "rate_limit_retried", sa.Boolean(), server_default="0", nullable=False
        ),
    )
    op.add_column("migrations", sa.Column("current_track_id", sa.Integer()))
    op.add_column("playlists", sa.Column("source_count", sa.Integer()))
    op.add_column("playlists", sa.Column("source_entries", sa.JSON()))
    op.add_column("playlist_items", sa.Column("source_track_available", sa.Boolean()))
    op.add_column(
        "migrations",
        sa.Column(
            "active_slot",
            sa.Integer(),
            sa.Computed(
                "CASE WHEN status IN ('FETCHING', 'MATCHING', 'PAUSED', "
                "'WAITING_RATE_LIMIT', 'WAITING_QUOTA') THEN 1 END",
                persisted=False,
            ),
        ),
    )
    op.create_index("uq_migrations_active", "migrations", ["active_slot"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_migrations_active", table_name="migrations")
    op.drop_column("migrations", "active_slot")
    op.drop_column("playlist_items", "source_track_available")
    op.drop_column("playlists", "source_entries")
    op.drop_column("playlists", "source_count")
    op.drop_column("migrations", "current_track_id")
    op.drop_column("migrations", "rate_limit_retried")
    op.drop_column("migrations", "resume_at")
    op.drop_column("migrations", "phase")
