"""Persist Spotify candidate searches and their results.

Revision ID: 0003
"""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _reasons() -> sa.Column:
    return sa.Column(
        "reasons", sa.JSON(), server_default=sa.text("'[]'"), nullable=False
    )


def _search_attempts() -> sa.Column:
    return sa.Column(
        "search_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False
    )


def upgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Revision 0003 needs to inspect the installed SQLite schema")
    schema = sa.inspect(op.get_bind())
    if schema.has_table("matches"):
        # The original 0001 may have created matches and foreign keys to them.
        columns = {column["name"] for column in schema.get_columns("matches")}
        if "reasons" not in columns:
            op.add_column("matches", _reasons())
        if "search_attempts" not in columns:
            op.add_column("matches", _search_attempts())
        return

    op.create_table(
        "matches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "migration_id", sa.Integer(), sa.ForeignKey("migrations.id"), nullable=False
        ),
        sa.Column("track_id", sa.Integer(), sa.ForeignKey("tracks.id"), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("target_track_id", sa.String(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("candidates", sa.JSON(), nullable=False),
        sa.Column("manually_selected", sa.Boolean(), nullable=False),
        sa.Column("error_message", sa.String(), nullable=True),
        _reasons(),
        _search_attempts(),
        sa.UniqueConstraint("migration_id", "track_id", name="uq_matches_track"),
        sa.UniqueConstraint("migration_id", "id", name="uq_matches_migration_id"),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 100", name="ck_matches_confidence"
        ),
    )


def downgrade() -> None:
    if op.get_context().as_sql:
        raise CommandError("Downgrade 0003 needs a live schema check")
    connection = op.get_bind()
    if sa.inspect(connection).has_table("import_items"):
        raise CommandError(
            "Cannot downgrade 0003 while legacy import tables are present"
        )
    if connection.exec_driver_sql("SELECT 1 FROM matches LIMIT 1").first():
        raise CommandError("Cannot downgrade 0003 while matches are present")
    op.drop_table("matches")
