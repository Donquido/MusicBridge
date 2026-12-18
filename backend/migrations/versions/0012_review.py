"""Optimistic review versions and pending Spotify track references."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "matches",
        sa.Column("decision_version", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column("matches", sa.Column("pending_spotify_id", sa.String, nullable=True))


def downgrade() -> None:
    if (
        op.get_context().as_sql
        or op.get_bind()
        .exec_driver_sql(
            "SELECT 1 FROM matches WHERE pending_spotify_id IS NOT NULL LIMIT 1"
        )
        .first()
    ):
        raise CommandError("Cannot discard pending or unverified Spotify references")
    op.drop_column("matches", "pending_spotify_id")
    op.drop_column("matches", "decision_version")
