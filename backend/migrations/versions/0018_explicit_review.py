"""Keep explicit evidence and undo scoped to one migration."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("migrations", sa.Column("explicit_review", sa.JSON, nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM migrations WHERE explicit_review IS NOT NULL LIMIT 1")
    ):
        raise CommandError("Cannot discard explicit evidence and review history")
    op.drop_column("migrations", "explicit_review")
