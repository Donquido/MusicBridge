"""Track the ordered playlist batches and the last verified snapshot.

Revision ID: 0008
"""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("playlists", sa.Column("fill_snapshot_id", sa.String()))
    op.add_column("playlists", sa.Column("filled_at", sa.DateTime()))
    op.add_column("import_items", sa.Column("target_position", sa.Integer()))
    op.create_index(
        "uq_import_items_target_position",
        "import_items",
        ["migration_id", "target_playlist_id", "target_position"],
        unique=True,
        sqlite_where=sa.text("target_position IS NOT NULL"),
    )


def downgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Downgrade 0008 needs to check playlist filling progress")
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT 1 FROM playlists WHERE filled_at IS NOT NULL "
            "UNION ALL SELECT 1 FROM import_items WHERE target_position IS NOT NULL LIMIT 1"
        )
        .first()
    ):
        raise CommandError(
            "Cannot downgrade 0008 while playlist filling progress exists"
        )
    op.drop_index("uq_import_items_target_position", table_name="import_items")
    op.drop_column("import_items", "target_position")
    op.drop_column("playlists", "filled_at")
    op.drop_column("playlists", "fill_snapshot_id")
