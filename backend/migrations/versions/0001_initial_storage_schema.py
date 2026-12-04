"""Initial storage schema

Revision ID: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "connections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("external_user_id", sa.String(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=True),
        sa.Column("encrypted_credentials", sa.LargeBinary(), nullable=False),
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
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider", "external_user_id", name="uq_connections_account"
        ),
    )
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
    op.create_table(
        "matches",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("migration_id", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("target_track_id", sa.String(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("manually_selected", sa.Boolean(), nullable=False),
        sa.Column("error_message", sa.String(), nullable=True),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 100", name="ck_matches_confidence"
        ),
        sa.ForeignKeyConstraint(
            ["migration_id"],
            ["migrations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["tracks.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("migration_id", "id", name="uq_matches_migration_id"),
        sa.UniqueConstraint("migration_id", "track_id", name="uq_matches_track"),
    )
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
    op.create_table(
        "import_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("migration_id", sa.Integer(), nullable=False),
        sa.Column("match_id", sa.Integer(), nullable=False),
        sa.Column("target_playlist_id", sa.String(), nullable=True),
        sa.Column("source_position", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("imported_at", sa.DateTime(), nullable=True),
        sa.Column("error_message", sa.String(), nullable=True),
        sa.CheckConstraint(
            "(target_playlist_id IS NULL AND source_position IS NULL) OR "
            "(target_playlist_id IS NOT NULL AND source_position IS NOT NULL "
            "AND source_position >= 0)",
            name="ck_import_items_destination",
        ),
        sa.ForeignKeyConstraint(
            ["migration_id", "match_id"],
            ["matches.migration_id", "matches.id"],
        ),
        sa.ForeignKeyConstraint(
            ["migration_id", "target_playlist_id"],
            ["playlists.migration_id", "playlists.target_playlist_id"],
        ),
        sa.ForeignKeyConstraint(
            ["migration_id"],
            ["migrations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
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
    op.create_table(
        "playlist_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("playlist_id", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.Integer(), nullable=False),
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


def downgrade() -> None:
    op.drop_table("playlist_items")
    op.drop_index(
        "uq_import_items_liked_match",
        table_name="import_items",
        sqlite_where=sa.text("target_playlist_id IS NULL"),
    )
    op.drop_table("import_items")
    op.drop_index(
        "uq_playlists_liked_copy",
        table_name="playlists",
        sqlite_where=sa.text("source_playlist_id IS NULL"),
    )
    op.drop_table("playlists")
    op.drop_table("matches")
    op.drop_table("migrations")
    op.drop_table("tracks")
    op.drop_table("connections")
