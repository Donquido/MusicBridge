"""Persist the per-URI liked-track import journal.

Revision ID: 0006
"""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0006"
down_revision = "0005"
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
    if op.get_context().as_sql:
        raise CommandError("Revision 0006 needs to inspect the installed SQLite schema")
    if not sa.inspect(op.get_bind()).has_table("import_items"):
        op.create_table(
            "import_items",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "migration_id",
                sa.Integer(),
                sa.ForeignKey("migrations.id"),
                nullable=False,
            ),
            sa.Column("match_id", sa.Integer(), nullable=False),
            sa.Column("target_playlist_id", sa.String()),
            sa.Column("source_position", sa.Integer()),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("imported_at", sa.DateTime()),
            sa.Column("error_message", sa.String()),
            sa.ForeignKeyConstraint(
                ["migration_id", "match_id"], ["matches.migration_id", "matches.id"]
            ),
            sa.ForeignKeyConstraint(
                ["migration_id", "target_playlist_id"],
                ["playlists.migration_id", "playlists.target_playlist_id"],
            ),
            sa.CheckConstraint(
                "(target_playlist_id IS NULL AND source_position IS NULL) OR "
                "(target_playlist_id IS NOT NULL AND source_position IS NOT NULL "
                "AND source_position >= 0)",
                name="ck_import_items_destination",
            ),
            sa.UniqueConstraint(
                "migration_id",
                "target_playlist_id",
                "source_position",
                name="uq_import_items_position",
            ),
        )
        op.create_index(
            "uq_import_items_liked_match",
            "import_items",
            ["migration_id", "match_id"],
            unique=True,
            sqlite_where=sa.text("target_playlist_id IS NULL"),
        )
    op.add_column("import_items", sa.Column("track_uri", sa.String()))
    op.add_column("import_items", sa.Column("batch_index", sa.Integer()))
    op.add_column("import_items", sa.Column("initially_saved", sa.Boolean()))
    op.add_column(
        "import_items",
        sa.Column("save_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_index(
        "uq_import_items_liked_uri",
        "import_items",
        ["migration_id", "track_uri"],
        unique=True,
        sqlite_where=sa.text("target_playlist_id IS NULL"),
    )
    op.create_index(
        "ix_import_items_batch", "import_items", ["migration_id", "batch_index"]
    )
    _reserve_for(WORK_STATES)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Downgrade 0006 needs to check the import journal")
    if op.get_bind().exec_driver_sql("SELECT 1 FROM import_items LIMIT 1").first():
        raise CommandError(
            "Cannot downgrade 0006 while the import journal contains rows"
        )
    op.drop_table("import_items")
    _reserve_for(tuple(status for status in WORK_STATES if status != "IMPORTING"))
