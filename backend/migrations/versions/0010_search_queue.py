"""Store in-progress page cursors without rewriting legacy matches."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "search_queue",
        sa.Column(
            "migration_id",
            sa.Integer,
            sa.ForeignKey("migrations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("track_id", sa.Integer, sa.ForeignKey("tracks.id"), primary_key=True),
        sa.Column("pass_number", sa.Integer, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("cursor", sa.JSON, nullable=False),
        sa.Column("last_error", sa.String),
    )


def downgrade() -> None:
    if (
        op.get_context().as_sql
        or op.get_bind().exec_driver_sql("SELECT 1 FROM search_queue LIMIT 1").first()
    ):
        raise CommandError("Cannot discard an unverified or non-empty search queue")
    op.drop_table("search_queue")
