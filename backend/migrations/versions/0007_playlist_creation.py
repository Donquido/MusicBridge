"""Persist private playlist creation attempts and manual outcomes.

Revision ID: 0007
"""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

WORK_STATES = (
    "FETCHING",
    "MATCHING",
    "IMPORTING",
    "PAUSED",
    "WAITING_RATE_LIMIT",
    "WAITING_QUOTA",
)


def _reserve_for(states: tuple[str, ...]) -> None:
    op.drop_index("uq_migrations_active", table_name="migrations")
    op.drop_column("migrations", "active_slot")
    statuses = ", ".join(map(repr, states))
    op.add_column(
        "migrations",
        sa.Column(
            "active_slot",
            sa.Integer(),
            sa.Computed(
                f"CASE WHEN status IN ({statuses}) THEN 1 END", persisted=False
            ),
        ),
    )
    op.create_index("uq_migrations_active", "migrations", ["active_slot"], unique=True)


def upgrade() -> None:
    op.add_column("playlists", sa.Column("creation_status", sa.String()))
    op.add_column("playlists", sa.Column("creation_attempted_at", sa.DateTime()))
    op.add_column("playlists", sa.Column("creation_error", sa.String()))
    _reserve_for((*WORK_STATES, "WAITING_PLAYLIST_RESOLUTION"))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Downgrade 0007 needs to check playlist creation attempts")
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT 1 FROM playlists WHERE creation_attempted_at IS NOT NULL LIMIT 1"
        )
        .first()
    ):
        raise CommandError(
            "Cannot downgrade 0007 while playlist creation attempts exist"
        )
    op.drop_column("playlists", "creation_error")
    op.drop_column("playlists", "creation_attempted_at")
    op.drop_column("playlists", "creation_status")
    _reserve_for(WORK_STATES)
