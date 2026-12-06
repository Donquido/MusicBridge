"""Source collection snapshots.

Revision ID: 0002
"""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

SOURCE_TABLES = ("migrations", "tracks", "playlists", "playlist_items")


def upgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Revision 0002 needs to inspect the installed SQLite schema")
    schema = sa.inspect(op.get_bind())
    tables = set(schema.get_table_names())
    if "tracks" not in tables:
        op.create_table(
            "tracks",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("provider", sa.String(), nullable=False),
            sa.Column("source_id", sa.String(), nullable=False),
            sa.Column("title", sa.String(), nullable=False),
            sa.Column("artists", sa.JSON(), nullable=False),
            sa.Column("album", sa.String(), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            sa.Column("isrc", sa.String(), nullable=True),
            sa.Column("metadata", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("provider", "source_id", name="uq_tracks_source"),
        )
    if "migrations" not in tables:
        op.create_table(
            "migrations",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("source_connection_id", sa.Integer(), nullable=False),
            sa.Column("target_connection_id", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("options", sa.JSON(), nullable=False),
            sa.Column("error_message", sa.String(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                server_default=sa.text("(CURRENT_TIMESTAMP)"),
                nullable=False,
            ),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(
                ["source_connection_id"],
                ["connections.id"],
            ),
            sa.ForeignKeyConstraint(
                ["target_connection_id"],
                ["connections.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
        )
    if "playlists" not in tables:
        op.create_table(
            "playlists",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("migration_id", sa.Integer(), nullable=False),
            sa.Column("source_playlist_id", sa.String(), nullable=True),
            sa.Column("target_playlist_id", sa.String(), nullable=True),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("description", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.ForeignKeyConstraint(
                ["migration_id"],
                ["migrations.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "migration_id", "source_playlist_id", name="uq_playlists_source"
            ),
            sa.UniqueConstraint(
                "migration_id", "target_playlist_id", name="uq_playlists_target"
            ),
        )
        op.create_index(
            "uq_playlists_liked_copy",
            "playlists",
            ["migration_id"],
            unique=True,
            sqlite_where=sa.text("source_playlist_id IS NULL"),
        )
    if "playlist_items" not in tables:
        op.create_table(
            "playlist_items",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("playlist_id", sa.Integer(), nullable=False),
            sa.Column("track_id", sa.Integer(), nullable=True),
            sa.Column("source_album_id", sa.String(), nullable=True),
            sa.Column(
                "available", sa.Boolean(), server_default=sa.true(), nullable=False
            ),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("added_at", sa.DateTime(), nullable=True),
            sa.CheckConstraint("position >= 0", name="ck_playlist_items_position"),
            sa.ForeignKeyConstraint(
                ["playlist_id"],
                ["playlists.id"],
            ),
            sa.ForeignKeyConstraint(
                ["track_id"],
                ["tracks.id"],
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "playlist_id", "position", name="uq_playlist_items_position"
            ),
        )

    else:
        columns = {
            column["name"]: column for column in schema.get_columns("playlist_items")
        }
        # Original 0001 has the same keys and positions. Evolve only the entry fields.
        with op.batch_alter_table("playlist_items") as batch:
            if not columns["track_id"]["nullable"]:
                batch.alter_column(
                    "track_id", existing_type=sa.Integer(), nullable=True
                )
            if "source_album_id" not in columns:
                batch.add_column(sa.Column("source_album_id", sa.String()))
            if "available" not in columns:
                batch.add_column(
                    sa.Column(
                        "available",
                        sa.Boolean(),
                        server_default=sa.true(),
                        nullable=False,
                    )
                )


def downgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Downgrade 0002 needs a live schema check")
    connection = op.get_bind()
    tables = set(sa.inspect(connection).get_table_names())
    if tables & {"matches", "import_items"}:
        raise CommandError(
            "Cannot downgrade 0002 while legacy import tables are present"
        )
    if any(
        connection.exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1").first()
        for table in SOURCE_TABLES
    ):
        raise CommandError("Cannot downgrade 0002 while source snapshots are present")
    for table in reversed(SOURCE_TABLES):
        op.drop_table(table)
