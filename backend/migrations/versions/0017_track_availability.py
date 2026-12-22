"""Look up available occurrences for a batch of source tracks."""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

INDEX = "ix_playlist_items_track_available"


def upgrade() -> None:
    op.create_index(INDEX, "playlist_items", ["track_id", "available", "playlist_id"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name="playlist_items")
