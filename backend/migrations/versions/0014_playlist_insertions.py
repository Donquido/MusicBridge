"""Store the current insertion checkpoint separately from the immutable plan."""

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("import_portions", sa.Column("insertions", sa.JSON, nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM import_portions WHERE insertions IS NOT NULL LIMIT 1")
    ):
        raise CommandError("Cannot discard playlist insertion checkpoints")
    op.drop_column("import_portions", "insertions")
