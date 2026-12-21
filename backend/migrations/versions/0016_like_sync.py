"""Freeze likes comparison independently of subsequent history changes."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("migrations", sa.Column("like_sync", sa.JSON, nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM migrations WHERE like_sync IS NOT NULL LIMIT 1")
    ):
        raise CommandError("Cannot discard likes comparisons and pending imports")
    op.drop_column("migrations", "like_sync")
