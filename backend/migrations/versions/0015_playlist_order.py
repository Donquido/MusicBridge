"""Per-playlist order of original occurrences, including gaps."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("playlists", sa.Column("order_draft", sa.JSON, nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM playlists WHERE order_draft IS NOT NULL LIMIT 1")
    ):
        raise CommandError("Cannot discard playlist order drafts")
    op.drop_column("playlists", "order_draft")
